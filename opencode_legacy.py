"""Protect the verified vendor bin itself (also reached by cached paths and npm shims)."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import sysconfig
import tempfile
import zipfile


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
        return h.hexdigest()


def _paths(path: Path) -> tuple[Path, Path]:
    # Keep JS backends adjacent to their original relative imports and package.json.
    return (path.with_name(".agent-toolchain-backend-" + path.name),
            path.with_name(".agent-toolchain-" + path.name + ".json"))


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and path.resolve() == path.absolute()


def _record(path: Path, *, allow_prepared: bool = False) -> dict | None:
    backend, meta = _paths(path)
    if not os.path.lexists(meta):
        if os.path.lexists(backend):
            raise ValueError(f"резервный файл без записи ownership: {backend}")
        return None
    if not _regular(meta) or meta.stat().st_size > 4096:
        raise ValueError(f"не подтверждены файлы защиты для {path}")
    data = json.loads(meta.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("path") != str(path):
        raise ValueError(f"не подтверждена запись {meta}")
    if allow_prepared and not os.path.lexists(backend) and data.get("backend") == _digest(path):
        return data
    if not _regular(backend) or data.get("backend") != _digest(backend):
        raise ValueError(f"не подтверждён оригинал OpenCode: {backend}")
    return data


def guarded_backend(path: Path) -> Path:
    data = _record(path)
    if data is None:
        return path  # pre-migration; the public guard can already proxy this program
    if not _regular(path) or _digest(path) != data.get("guard"):
        raise ValueError(f"защита по прежнему пути не подтверждена: {path}; выполните toolchainctl apply")
    return _paths(path)[0]


def _wrapper(path: Path) -> bytes:
    # Use the stable installed core and its exact interpreter, not PATH or a release that may be retired.
    args = [sys.executable, "-E", "-s", "-B", str(Path(__file__).resolve()), str(path)]
    if path.suffix.lower() in {".js", ".mjs", ".cjs"}:
        return ("#!/usr/bin/env node\n"
                "import('node:child_process').then(({spawnSync}) => {\n"
                f"  const [python, ...args] = {json.dumps(args)};\n"
                "  const r = spawnSync(python, [...args, ...process.argv.slice(2)], {stdio:'inherit'});\n"
                "  process.exitCode = r.status ?? 78;\n"
                "}).catch(() => { process.exitCode = 78; });\n").encode()
    if os.name != "nt":
        return ("#!/bin/sh\nexec " + shlex.join(args) + ' "$@"\n').encode()

    # pip's architecture-matched distlib console launcher is a real PE executable,
    # not a .cmd renamed to .exe. No compiler or download during apply.
    from importlib.resources import files
    platform = sysconfig.get_platform().lower()
    stub = {"win32": "t32.exe", "win-amd64": "t64.exe", "win-arm64": "t64-arm.exe"}.get(platform)
    if not stub:
        raise ValueError(f"нет поддерживаемого guard .exe для {platform}")
    try:
        pe = files("pip._vendor.distlib").joinpath(stub).read_bytes()
    except (ImportError, FileNotFoundError) as exc:
        raise ValueError("для guard .exe необходим console launcher из pip этого Python") from exc
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr(zipfile.ZipInfo("__main__.py"),
                         "import subprocess,sys\n"
                         f"sys.exit(subprocess.call({args!r} + sys.argv[1:]))\n")
    return pe + f'#!"{sys.executable}"\n'.encode() + payload.getvalue()


def _publish(stage: Path, path: Path, original: str) -> None:
    try:
        stage.replace(path)
    except OSError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33, 1224):
            raise
        if not _regular(path) or _digest(path) != original:
            raise
        from opencode_winlock import replace_open_file
        try:
            replace_open_file(stage, path)
        except OSError as retry:
            if getattr(retry, "winerror", None) in (1, 50, 87, 120):
                # Unsupported by this OS/filesystem; report the original sharing error.
                raise exc from retry
            raise


def reconcile(path: Path, *, check: bool) -> bool:
    """Caller has verified the native install or npm bin declaration without executing it."""
    if not path.is_relative_to(Path.home().resolve()) or not _regular(path):
        raise ValueError(f"guard устанавливается только в обычный файл пользовательской установки: {path}")
    if os.name != "nt" and any(p.stat().st_uid != os.getuid() or p.stat().st_mode & stat.S_IWOTH
                               for p in (path, path.parent)):
        raise ValueError(f"небезопасный владелец или права: {path}")
    backend, meta = _paths(path)
    record = _record(path, allow_prepared=True)
    current = _digest(path)
    if record and current == record.get("guard"):
        if current != hashlib.sha256(_wrapper(path)).hexdigest():
            raise ValueError(f"guard не совпадает с ожидаемой точкой входа: {path}")
        return False
    if record and current != record.get("backend"):
        raise ValueError(f"файл изменён вне toolchain; сохранены {path} и {backend}")
    if check:
        raise ValueError(f"прежний путь {path} ещё запускает оригинал; требуется toolchainctl apply")
    with path.open("rb") as stream:
        magic = stream.read(4)
    if path.suffix.lower() not in (".js", ".mjs", ".cjs") and not (
        magic[:2] == b"MZ" if os.name == "nt" else magic == b"\x7fELF"
    ):
        raise ValueError(f"неизвестный формат оригинала: {path}")
    wrapper = _wrapper(path)
    desired = {"schema": 1, "path": str(path), "backend": current, "guard": hashlib.sha256(wrapper).hexdigest()}
    if record and record != desired:
        raise ValueError(f"неоднозначное незавершённое обновление: {meta}")
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".agent-toolchain-stage-") as tmp:
        stage = Path(tmp) / "launcher"
        stage.write_bytes(wrapper)
        stage.chmod(path.stat().st_mode & 0o777)
        if not os.path.lexists(backend):
            saved = Path(tmp) / "original"
            shutil.copy2(path, saved)
            if _digest(saved) != current:
                raise ValueError(f"оригинал изменился во время копирования: {path}")
            checkpoint = Path(tmp) / "record"
            checkpoint.write_text(json.dumps(desired), encoding="utf-8")
            # Exclusive publication: never overwrite another transaction's backup or marker.
            if not record:
                os.link(checkpoint, meta)
            os.link(saved, backend)
        if _record(path) != desired or not _regular(path) or _digest(path) != current:
            raise ValueError(f"оригинал изменился перед публикацией: {path}")
        _publish(stage, path, current)
        if guarded_backend(path) != backend:
            raise ValueError(f"не удалось подтвердить установленную защиту: {path}")
    return True


if __name__ == "__main__":
    # This is the old-path entrypoint. Never fall through to the original
    # or look up another wrapper in the caller's inherited PATH.
    from proxy_tools import launch
    sys.exit(launch("opencode", sys.argv[2:], guarded=True, legacy_origin=Path(sys.argv[1])))
