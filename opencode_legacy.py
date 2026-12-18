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
import uuid


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
        return h.hexdigest()


def _package(path: Path) -> Path | None:
    return next((p for p in path.parents if p.parts[-3:] == ("node_modules", "@opencode", "cli")), None)


def _store(path: Path) -> Path | None:
    package = _package(path)
    if package is None:
        return None
    directory = package.parents[2] / ".agent-toolchain-opencode"
    if directory.resolve() != directory or not directory.is_relative_to(Path.home().resolve()):
        raise ValueError(f"небезопасный путь записи установки npm: {directory}")
    if directory.exists() and (not directory.is_dir() or (os.name != "nt" and (
            directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o022))):
        raise ValueError(f"небезопасные права каталога установки npm: {directory}")
    return directory


def _paths(path: Path) -> tuple[Path, Path]:
    # Keep only the execution copy adjacent to JS imports. npm owns that whole tree.
    store = _store(path)
    meta = store / "install.json" if store else path.with_name(".agent-toolchain-" + path.name + ".json")
    return path.with_name(".agent-toolchain-backend-" + path.name), meta


def _regular(path: Path) -> bool:
    info = path.lstat() if os.path.lexists(path) else None
    return bool(info and stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400)


def _record(path: Path) -> dict | None:
    backend, meta = _paths(path)
    if not os.path.lexists(meta):
        adjacent = path.with_name(".agent-toolchain-" + path.name + ".json")
        if meta != adjacent and os.path.lexists(adjacent):
            meta = adjacent  # migrate a pre-release record only after full backend verification
        elif _store(path) and meta.parent.exists() and any(meta.parent.glob("sha256-*")):
            raise ValueError(f"утрачена запись установки: {meta}")
    if not os.path.lexists(meta):
        if os.path.lexists(backend):
            raise ValueError(f"резервный файл без записи ownership: {backend}")
        return None
    if not _regular(meta) or meta.stat().st_size > 4096:
        raise ValueError(f"не подтверждены файлы защиты для {path}")
    data = json.loads(meta.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("schema") not in (1, 2)
            or not isinstance(data.get("path"), str) or (Path(data["path"]) != path and
                (not _package(path) or _package(Path(data["path"])) != _package(path)))
            or not all(isinstance(data.get(k), str) and re.fullmatch("[0-9a-f]{64}", data[k])
                       for k in ("backend", "guard"))):
        raise ValueError(f"не подтверждена запись {meta}")
    if "swap" in data and (not isinstance(data.get("source"), str)
                           or not re.fullmatch("[0-9a-f]{64}", data["source"])):
        raise ValueError(f"не подтверждён checkpoint замены: {meta}")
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
    if os.name != "nt" and not os.access(backend, os.X_OK):
        raise ValueError(f"backend нельзя выполнить: {backend}; проверьте право исполнения и параметры монтирования")
    before = _stamp(backend)
    if quick and before is not None and before == data.get("stamp"):
        return before
    if _digest(backend) != data["backend"] or _stamp(backend) != before:
        raise ValueError(f"сохранённый backend изменён: {backend}")
    return before


def _vendor_drift(path: Path, current: str) -> ValueError:
    return ValueError(f"прямой путь {path} не защищён. После проверки происхождения файла: "
                      f"toolchainctl adopt opencode-backend --expected-sha {current}")


def native_entrypoint() -> Path:
    # The installation directory can be a link to another volume. Keep the
    # final component separate: a link in place of the executable is not proof.
    return (Path.home() / ".opencode/bin").resolve() / ("opencode.exe" if os.name == "nt" else "opencode")


def guarded_backend(path: Path) -> Path:
    path = path.parent.resolve() / path.name
    data = _record(path)
    if data is None:
        if path == native_entrypoint() and native_version(path) is None:
            raise ValueError(f"не подтверждён native release OpenCode V2: {path}")
        return path  # pre-migration; the public guard can already proxy this program
    if Path(data["path"]) != path:
        raise _vendor_drift(path, _digest(path))
    if "source" in data or not _regular(path) or not path.is_relative_to(Path.home().resolve()):
        raise ValueError(f"защита по пути {path} не подтверждена; выполните toolchainctl check")
    current = _digest(path)
    if current != data["guard"]:
        if current == data["backend"]:
            raise ValueError(f"{path}: для восстановления guard выполните toolchainctl apply")
        raise _vendor_drift(path, current)
    if data.get("package_version"):
        from setup_inventory import npm_opencode_version
        if npm_opencode_version(_package(path)) != data["package_version"]:
            raise ValueError(f"метаданные npm изменены при установленном guard: {path}; восстановите пакет у производителя")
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


def _capture_replace(stage: Path, path: Path, displaced: Path) -> None:
    """Exchange names without discarding an unobserved destination inode."""
    if os.path.lexists(displaced):
        raise ValueError(f"путь для вытесненного файла занят: {displaced}")
    if os.name == "nt":
        from opencode_winlock import replace_open_file
        replace_open_file(stage, path, displaced)
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2"):
        raise ValueError("нет renameat2 для безопасной замены; исходный файл сохранён")
    exchange = libc.renameat2
    exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    exchange.restype = ctypes.c_int
    os.link(stage, displaced)
    if exchange(-100, os.fsencode(displaced), -100, os.fsencode(path), 2):  # RENAME_EXCHANGE
        code = ctypes.get_errno()
        displaced.unlink()  # syscall failed: this is still the staged link
        raise OSError(code, os.strerror(code), str(path))


def _finish_exchange(path: Path, displaced: Path, original: str, guard: str) -> None:
    other = displaced.with_suffix(".concurrent")
    if os.path.lexists(other):
        raise ValueError(f"несколько одновременных замен: проверьте {path}, {displaced} и {other}; файлы сохранены")
    if not os.path.lexists(displaced):
        return
    if not _regular(displaced):
        raise ValueError(f"необычный вытесненный файл сохранён: {displaced}")
    observed = _digest(displaced)
    if not os.path.lexists(path):
        # ReplaceFileW can leave the destination under its backup name on error 1177.
        try:
            os.link(displaced, path)  # never overwrite a newly arrived vendor update
        except OSError as exc:
            raise ValueError(f"публикация {path} прервана; фактический исходный файл сохранён: {displaced}") from exc
    if observed in (original, guard):
        displaced.unlink()
        return
    if _regular(path) and _digest(path) == guard:
        # Restore the racing update, retaining even a second writer's bytes.
        _capture_replace(displaced, path, other)
        if not _regular(other) or _digest(other) != guard:
            raise ValueError(f"обнаружена ещё одна замена: сохранены {path} и {other}; требуется проверка")
        other.unlink()
        displaced.unlink(missing_ok=True)
        raise _vendor_drift(path, observed)
    raise ValueError(f"конкурирующая запись: вытесненный файл сохранён в {displaced}, проверьте его и {path}")


def _displaced_path(path: Path, token: str) -> Path:
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("неизвестная запись незавершённой замены")
    # Outside the staging TemporaryDirectory (and outside an npm package tree).
    return _paths(path)[1].parent / (".agent-toolchain-swap-" + token + ".saved")


def _publish(stage: Path, path: Path, original: str) -> None:
    rec = _record(path) or {}
    displaced = _displaced_path(path, rec.get("swap", uuid.uuid4().hex))
    guard = _digest(stage)
    try:
        _capture_replace(stage, path, displaced)
    except OSError:
        _finish_exchange(path, displaced, original, guard)
        raise
    _finish_exchange(path, displaced, original, guard)


def _validate_program(path: Path) -> None:
    if os.name != "nt" and not os.access(path, os.X_OK):
        raise ValueError(f"программа недоступна для исполнения: {path}")
    with path.open("rb") as stream:
        magic = stream.read(4)
    if path.suffix.lower() not in (".js", ".mjs", ".cjs") and not (
        magic[:2] == b"MZ" if os.name == "nt" else magic == b"\x7fELF"
    ):
        raise ValueError(f"неизвестный формат оригинала: {path}")

@contextmanager
def _writer_lock(path: Path):
    lock = _paths(path)[1].with_suffix(".lock")
    if _store(path):
        lock.parent.mkdir(mode=0o700, exist_ok=True)
    with writer_lock_file(lock):
        yield


@contextmanager
def writer_lock_file(lock: Path):
    """Keep the inode stable across writers. OS releases the lock on process exit."""
    marker = b"agent-toolchain:opencode-writer:v1\n"
    if not os.path.lexists(lock):
        with tempfile.TemporaryDirectory(dir=lock.parent) as tmp:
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


# SHA-256 of package/bin/opencode[.exe] from @opencode/cli-{linux,windows}-x64
# registry tarballs, verified against each exact version's dist.integrity (SHA-512).
_NATIVE_RELEASES = {
    "1a8ef837bb8bdd06f2e16e0ed1a49b05aefb96b95102834dbb178cdd6223205d": "2.3.1",
    "e6543f6e5c39c40971ba38afd1819ac852c29ac735b5a89065d3d148d47f27ad": "2.3.2",
    "0ca5e1a52f4854d8c75b60bd10de1bcde087defbde90f1344e6d65dd0c242971": "2.4.6",
    "2359c8c132539db61f2c33d3d72a0d9310f1e12b8e9d36afc8bb46a923a56f47": "2.4.6",
    "523b1502d1d556998b0904235cef65eb1d8cf8362b4e2faa7ae7a170c9a44cd4": "2.4.2",
    "e6c299e3276d7f693eebaf24447101fa61a987be160d2ab0d1edeb90a7452e51": "2.4.2",
}


def native_version(path: Path) -> str | None:
    record = _record(path)
    if record and _digest(path) == record["guard"]:
        guarded_backend(path)
        return _NATIVE_RELEASES.get(record["backend"])
    return _NATIVE_RELEASES.get(_digest(path))


def reconcile_installation(path: Path, *, check: bool, expected_sha: str | None = None,
                           packaged_source: Path | None = None, expected_placeholder: str | None = None,
                           expected_payload_sha: str | None = None) -> bool:
    # Support npm installs with lifecycle scripts disabled. The reviewed hash is
    # the platform payload's, not the diagnostic stub's.
    package = _package(path)
    if packaged_source is None and package:
        store = package.parents[2] / ".agent-toolchain-opencode"
        if os.path.lexists(store / "fresh-install.json") and not os.path.lexists(store / "install.json"):
            raise ValueError(f"не завершена первая установка npm: {package}; "
                             "для первой записи защиты нужен проверенный релиз из toolchainctl apply")
    if (packaged_source is None and package and path.name == "opencode.exe" and _regular(path)
            and path.stat().st_size <= 4096 and path.read_bytes().startswith(b'echo "Error: @opencode/cli')):
        from setup_inventory import npm_opencode_version
        from setup_opencode_npm_fresh import platform_source
        vendor, packaged_source, expected_placeholder = platform_source(package, npm_opencode_version(package))
        if vendor != path:
            raise ValueError(f"не подтверждена заглушка npm: {path}")
    return reconcile(path, check=check, expected_sha=expected_sha, verify_release=True,
                     packaged_source=packaged_source, expected_placeholder=expected_placeholder,
                     expected_payload_sha=expected_payload_sha)


def reconcile(path: Path, *, check: bool, expected_sha: str | None = None,
              verify_release: bool = False, packaged_source: Path | None = None,
              expected_placeholder: str | None = None, expected_payload_sha: str | None = None) -> bool:
    """Caller verified native location/npm metadata. Never execute the candidate to identify it."""
    if not _regular(path):
        raise ValueError(f"нужен обычный файл, а не ссылка: {path}")
    path = path.resolve(strict=True)
    if not path.is_relative_to(Path.home().resolve()):
        raise ValueError(f"физический путь установки вне домашнего каталога: {path}")
    if os.name != "nt" and any(p.stat().st_uid != os.getuid() or p.stat().st_mode & stat.S_IWOTH
                               for p in (path, path.parent)):
        raise ValueError(f"небезопасный владелец или права: {path}")
    if expected_sha is not None and (not _record(path) or _digest(packaged_source or path) != expected_sha):
        raise ValueError(f"нет записи установки или изменился проверенный SHA-256: {path}")
    with nullcontext() if check else _writer_lock(path):
        return _reconcile_locked(path, check, expected_sha, verify_release,
                                 packaged_source, expected_placeholder, expected_payload_sha)


def _reconcile_locked(path: Path, check: bool, expected_sha: str | None,
                      verify_release: bool, packaged_source: Path | None,
                      expected_placeholder: str | None, expected_payload_sha: str | None) -> bool:
    record = _record(path)
    if record and "swap" in record:
        saved = _displaced_path(path, record["swap"])
        if os.path.lexists(saved) or os.path.lexists(saved.with_suffix(".concurrent")):
            if check:
                raise ValueError(f"незавершённая публикация {path}; сохранён {saved}; повторите toolchainctl apply")
            _finish_exchange(path, saved, record["source"], record["guard"])
    current = _digest(path)
    if packaged_source and (current != expected_placeholder or not _regular(packaged_source)):
        raise ValueError(f"заглушка или платформенный пакет изменились: {path}")
    if packaged_source and record and "source" in record and current != record["source"]:
        raise ValueError(f"заглушка изменилась после контрольной записи: {path}; файл сохранён")
    proposed = _digest(packaged_source) if packaged_source else current
    if expected_payload_sha is not None and (not packaged_source or proposed != expected_payload_sha):
        raise ValueError(f"платформенный файл не совпадает с закреплённым релизом: {packaged_source}")
    if expected_sha is not None and (not record or proposed != expected_sha):
        raise ValueError(f"нет записи установки или изменился проверенный SHA-256: {path}")
    wrapper = _wrapper(path)
    guard = hashlib.sha256(wrapper).hexdigest()
    backend_sha = record["backend"] if record else proposed
    versioned = bool(record and record.get("versioned"))
    package_version = None
    if verify_release or (record and record.get("package_version")):
        from setup_inventory import npm_opencode_version
        package = _package(path)
        if package is not None:
            package_version = npm_opencode_version(package)
            if not package_version:
                raise ValueError(f"не подтверждена версия V2 пакета npm: {package}")
        else:
            digest = backend_sha if record and current in (record["guard"], record.get("source")) else current
            if path != native_entrypoint() or digest not in _NATIVE_RELEASES:
                raise ValueError(f"неизвестный native release OpenCode V2: {path}; SHA-256 {digest}. "
                                 "Файл не изменён; используйте подтверждённый релиз или @opencode/cli@2.")
    if record:
        store = _store(path)
        archive = store / ("sha256-" + backend_sha) if store else None
        moved = Path(record["path"]) != path
        version_changed = record.get("package_version") not in (None, package_version)
        if version_changed and current in (record["guard"], guard):
            raise ValueError(f"метаданные npm изменены, но {path} всё ещё guard. Переустановите @opencode/cli@{package_version} "
                             "через npm, затем проверьте SHA-256 исходной программы перед adopt")
        # Never inspect paths supplied by an earlier record outside the active bin.
        backend = _backend(path, record)
        # Schema 1 also allowed the initial checkpoint to precede the backup.
        if archive and os.path.lexists(archive) and (not _regular(archive) or _digest(archive) != backend_sha):
            raise ValueError(f"повреждена сохранённая копия npm backend: {archive}")
        if moved or (not os.path.lexists(backend) and archive and archive.exists()):
            if not archive or not _regular(archive):
                raise ValueError("не подтверждена предыдущая установка npm")
            stamp = None
        elif os.path.lexists(backend) or proposed != backend_sha:
            stamp = _verify_backend(path, record)
        else:
            stamp = None
        if expected_sha is not None:
            if proposed in (guard, record["guard"]) or (not moved and not version_changed
                    and proposed in (backend_sha, record.get("source"))):
                raise ValueError("явное принятие не требуется; используйте toolchainctl apply")
            _validate_program(packaged_source or path)
            backend_sha, versioned = proposed, True
        elif moved or version_changed or (packaged_source and proposed != backend_sha):
            raise _vendor_drift(path, proposed)
        elif current == record["guard"] == guard and "source" not in record:
            if (not archive or archive.exists()) and os.path.lexists(backend) and (check or (record["schema"] == 2 and record.get("stamp") == stamp)):
                return False
            if check:
                raise ValueError(f"нужно восстановить сохранённую копию: toolchainctl apply ({path})")
        elif current not in (record["guard"], backend_sha, record.get("source")) and proposed != backend_sha:
            raise _vendor_drift(path, proposed)
    else:
        _validate_program(packaged_source or path)
    if check:
        raise ValueError(f"требуется завершить установку/обновление guard по пути {path}: toolchainctl apply")

    desired = {"schema": 2, "path": str(path), "backend": backend_sha, "guard": guard, "versioned": versioned}
    if package_version:
        desired["package_version"] = package_version
    pending = {**desired, "source": current, "swap": uuid.uuid4().hex}
    backend = _backend(path, desired)
    store = _store(path)
    archive = store / ("sha256-" + backend_sha) if store else None
    # A killed writer can leave this directory behind before the first receipt.
    # Keep npm scratch outside the release tree that the next apply must verify.
    stage_parent = store or path.parent
    if store is not None and store.stat().st_dev != path.parent.stat().st_dev:
        raise ValueError(f"для атомарной замены каталоги {store} и {path.parent} должны быть на одном томе")
    with tempfile.TemporaryDirectory(dir=stage_parent, prefix=".agent-toolchain-stage-") as tmp:
        directory = Path(tmp)
        stage = directory / "launcher"
        stage.write_bytes(wrapper)
        stage.chmod((packaged_source or path).stat().st_mode & 0o777)
        saved = directory / "original"
        if os.path.lexists(backend):
            _verify_backend(path, desired)
        elif proposed == backend_sha or (archive and _regular(archive)):
            shutil.copy2((packaged_source or path) if proposed == backend_sha else archive, saved)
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
        if archive and not os.path.lexists(archive):
            shutil.copy2(backend, saved)
            if _digest(saved) != backend_sha:
                raise ValueError(f"не подтверждена резервная копия {backend}")
            os.link(saved, archive)
        if archive and (not _regular(archive) or _digest(archive) != backend_sha):
            raise ValueError(f"не подтверждён архив {archive}")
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
