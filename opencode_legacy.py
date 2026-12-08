"""Protect the verified vendor bin itself (also reached by cached paths and npm shims)."""
from __future__ import annotations

import hashlib
from contextlib import contextmanager, nullcontext
import io
import json
import os
import re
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
    info = path.lstat() if os.path.lexists(path) else None
    return bool(info and stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400)


def _record(path: Path) -> dict | None:
    backend, meta = _paths(path)
    if not os.path.lexists(meta):
        if os.path.lexists(backend):
            raise ValueError(f"резервный файл без записи ownership: {backend}")
        return None
    if not _regular(meta) or meta.stat().st_size > 4096:
        raise ValueError(f"не подтверждены файлы защиты для {path}")
    data = json.loads(meta.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("schema") not in (1, 2)
            or not isinstance(data.get("path"), str) or Path(data["path"]) != path
            or not all(isinstance(data.get(k), str) and re.fullmatch("[0-9a-f]{64}", data[k])
                       for k in ("backend", "guard"))):
        raise ValueError(f"не подтверждена запись {meta}")
    return data


def _backend(path: Path, data: dict) -> Path:
    if data.get("versioned") is True:
        return path.with_name(f".agent-toolchain-{data['backend']}-{path.name}")
    return _paths(path)[0]


def _stamp(path: Path) -> list[int] | None:
    info = path.stat()
    # On Windows st_ctime may be creation time. Never use it as change time.
    change = info.st_ctime_ns
    if os.name == "nt":
        from opencode_winlock import file_change_time
        change = file_change_time(path)
    if not info.st_ino or not change:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change]


def _verify_backend(path: Path, data: dict, *, quick: bool = False) -> list[int] | None:
    backend = _backend(path, data)
    if not _regular(backend):
        raise ValueError(f"не подтверждён оригинал OpenCode: {backend}")
    before = _stamp(backend)
    if quick and before is not None and before == data.get("stamp"):
        return before
    if _digest(backend) != data["backend"] or _stamp(backend) != before:
        raise ValueError(f"сохранённый backend изменён: {backend}")
    return before


def _vendor_drift(path: Path, current: str) -> ValueError:
    return ValueError(f"прямой путь {path} не защищён. После проверки происхождения файла: "
                      f"toolchainctl adopt opencode-backend --expected-sha {current}")


def guarded_backend(path: Path) -> Path:
    path = path.parent.resolve() / path.name
    data = _record(path)
    if data is None:
        return path  # pre-migration; the public guard can already proxy this program
    if "source" in data or not _regular(path) or not path.is_relative_to(Path.home().resolve()):
        raise ValueError(f"защита по пути {path} не подтверждена; выполните toolchainctl check")
    current = _digest(path)
    if current != data["guard"]:
        if current == data["backend"]:
            raise ValueError(f"{path}: для восстановления guard выполните toolchainctl apply")
        raise _vendor_drift(path, current)
    _verify_backend(path, data, quick=True)
    return _backend(path, data)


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


def _validate_program(path: Path) -> None:
    with path.open("rb") as stream:
        magic = stream.read(4)
    if path.suffix.lower() not in (".js", ".mjs", ".cjs") and not (
        magic[:2] == b"MZ" if os.name == "nt" else magic == b"\x7fELF"
    ):
        raise ValueError(f"неизвестный формат оригинала: {path}")

@contextmanager
def _writer_lock(path: Path):
    """Keep the inode stable across writers. OS releases the lock on process exit."""
    lock = path.with_name(".agent-toolchain-" + path.name + ".lock")
    marker = b"agent-toolchain:opencode-writer:v1\n"
    if not os.path.lexists(lock):
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            src = Path(tmp) / "lock"
            src.write_bytes(marker)
            try:
                os.link(src, lock)
            except FileExistsError:
                pass
    if not _regular(lock):
        raise ValueError(f"неизвестный lock: {lock}")
    with lock.open("r+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stream.seek(0)
        if stream.read(len(marker) + 1) != marker:
            raise ValueError(f"неизвестный lock: {lock}")
        yield


def _write_record(path: Path, directory: Path, previous: dict | None, data: dict) -> None:
    if _record(path) != previous:
        raise ValueError(f"запись ownership изменилась: {path}")
    stage = directory / "record"
    stage.write_text(json.dumps(data), encoding="utf-8")
    meta = _paths(path)[1]
    if previous is None:
        os.link(stage, meta)
        stage.unlink()  # do not modify the published inode on the next write
    else:
        stage.replace(meta)


def reconcile(path: Path, *, check: bool, expected_sha: str | None = None) -> bool:
    """Caller verified native location/npm metadata. Never execute the candidate to identify it."""
    if not _regular(path):
        raise ValueError(f"нужен обычный файл, а не ссылка: {path}")
    path = path.resolve(strict=True)
    if not path.is_relative_to(Path.home().resolve()):
        raise ValueError(f"физический путь установки вне домашнего каталога: {path}")
    if os.name != "nt" and any(p.stat().st_uid != os.getuid() or p.stat().st_mode & stat.S_IWOTH
                               for p in (path, path.parent)):
        raise ValueError(f"небезопасный владелец или права: {path}")
    if expected_sha is not None and (not _record(path) or _digest(path) != expected_sha):
        raise ValueError(f"нет записи установки или изменился проверенный SHA-256: {path}")
    with nullcontext() if check else _writer_lock(path):
        return _reconcile_locked(path, check, expected_sha)


def _reconcile_locked(path: Path, check: bool, expected_sha: str | None) -> bool:
    record = _record(path)
    current = _digest(path)
    if expected_sha is not None and (not record or current != expected_sha):
        raise ValueError(f"нет записи установки или изменился проверенный SHA-256: {path}")
    wrapper = _wrapper(path)
    guard = hashlib.sha256(wrapper).hexdigest()
    backend_sha = record["backend"] if record else current
    versioned = bool(record and record.get("versioned"))
    if record:
        backend = _backend(path, record)
        # Schema 1 also allowed the initial checkpoint to precede the backup.
        if os.path.lexists(backend) or current != backend_sha:
            stamp = _verify_backend(path, record)
        else:
            stamp = None
        if expected_sha is not None:
            if current in (backend_sha, guard, record["guard"], record.get("source")):
                raise ValueError("явное принятие не требуется; используйте toolchainctl apply")
            _validate_program(path)
            backend_sha, versioned = current, True
        elif current == record["guard"] == guard and "source" not in record:
            if check or (record["schema"] == 2 and record.get("stamp") == stamp):
                return False
        elif current not in (record["guard"], backend_sha, record.get("source")):
            raise _vendor_drift(path, current)
    else:
        _validate_program(path)
    if check:
        raise ValueError(f"требуется завершить установку/обновление guard по пути {path}: toolchainctl apply")

    desired = {"schema": 2, "path": str(path), "backend": backend_sha, "guard": guard, "versioned": versioned}
    pending = {**desired, "source": current}
    backend = _backend(path, desired)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".agent-toolchain-stage-") as tmp:
        directory = Path(tmp)
        stage = directory / "launcher"
        stage.write_bytes(wrapper)
        stage.chmod(path.stat().st_mode & 0o777)
        saved = directory / "original"
        if os.path.lexists(backend):
            _verify_backend(path, desired)
        elif current == backend_sha:
            shutil.copy2(path, saved)
            if _digest(saved) != backend_sha:
                raise ValueError(f"оригинал изменился во время копирования: {path}")
        else:
            raise ValueError(f"нет подтверждённого backend: {backend}")
        if not _regular(path) or _digest(path) != current:
            raise ValueError(f"файл изменился перед записью checkpoint: {path}")
        if record != pending:
            _write_record(path, directory, record, pending)
        if saved.exists():
            os.link(saved, backend)
            saved.unlink()  # stabilize link count and ctime before recording the verified stamp
        stamp = _verify_backend(path, desired)
        if _record(path) != pending or not _regular(path) or _digest(path) != current:
            raise ValueError(f"оригинал изменился перед публикацией: {path}")
        if current != guard:
            _publish(stage, path, current)
        if not _regular(path) or _digest(path) != guard or _stamp(backend) != stamp:
            raise ValueError(f"не удалось подтвердить установленную защиту: {path}")
        final = {**desired, "stamp": stamp}
        _write_record(path, directory, pending, final)
        if _record(path) != final or guarded_backend(path) != backend:
            raise ValueError(f"не удалось подтвердить запись ownership после публикации: {path}")
    return True


if __name__ == "__main__":
    # This is the old-path entrypoint. Never fall through to the original
    # or look up another wrapper in the caller's inherited PATH.
    from proxy_tools import launch
    if len(sys.argv) < 2:
        print("guard: не указан путь установки OpenCode", file=sys.stderr)
        sys.exit(78)
    sys.exit(launch("opencode", sys.argv[2:], guarded=True, legacy_origin=Path(sys.argv[1])))
