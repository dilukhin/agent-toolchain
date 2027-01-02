#!/usr/bin/env python3
"""Cross-platform stdlib-only bootstrap publisher for the agent-toolchain core."""
from __future__ import annotations

import hashlib
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

SOURCE_ROOT = Path(__file__).resolve().parent
CORE_MARKER = ".agent-toolchain-managed-core.json"
ENTRYPOINT_MARKER = "agent-toolchain:managed-core-entrypoint:v1"

# Exact contract used by schema-1 markers that predate the self-describing payload list.
# Keep this historical list immutable: newer managed-core files belong only in REQUIRED_FILES.
LEGACY_REQUIRED_FILES_V1 = (
    "toolchainctl.py",
    "setup_core.py",
    "setup_core_adapter.py",
    "setup_lib.py",
    "setup_manifest.py",
    "setup_migration.py",
    "setup_runtime.py",
    "setup_runtime_legacy.py",
    "setup_managed_tools.py",
    "setup_tool_skills.py",
    "setup_tool_skills_impl.py",
    "setup_path.py",
    "setup_inventory.py",
    "setup_tools.py",
    "config_data.json",
)
LEGACY_REQUIRED_TREES_V1 = ("templates", "skills/remote-long-running")

# Current publish contract. Self-describing markers record this exact payload, so it may grow.
REQUIRED_FILES = (
    "toolchainctl.py",
    "setup_core.py",
    "setup_core_adapter.py",
    "setup_lib.py",
    "setup_manifest.py",
    "setup_migration.py",
    "setup_runtime.py",
    "setup_runtime_legacy.py",
    "setup_managed_tools.py",
    "setup_tool_skills.py",
    "setup_tool_skills_impl.py",
    "setup_path.py",
    "setup_inventory.py",
    "setup_agent_inventory.py",
    "setup_agent_roles.py",
    "setup_models.py",
    "setup_profiles.py",
    "setup_model_catalog.py",
    "setup_model_advice.py",
    "setup_external_updates.py",
    "setup_tools.py",
    "setup_yc_transitional_guard.py",
    "setup_yc_owner_component.py",
    "setup_yc_owner_release.py",
    "setup_yc_owner_operator.py",
    "yc_owner_client.py",
    "yc_transitional_entry.py",
    "bootstrap_core.py",
    "proxy_tools.py",
    "opencode_legacy.py",
    "opencode_winlock.py",
    "setup_opencode_npm_fresh.py",
    "core_identity.py",
    "toolchain_state.py",
    "setup_workspace_trust.py",
    "project_profile_launch.py",
    "setup_project_profile.py",
    "setup_project_preview.py",
    "project_git_status.py",
    "setup_project_git.py",
    "setup_project_revision.py",
    "setup_opencode_permissions_pilot_metrics.py",
    "setup_opencode_permissions_pilot.py",
    "setup_opencode_permissions_pilot_impl.py",
    "setup_opencode_permissions_pilot_source.py",
    "setup_opencode_permissions_pilot_control.py",
    "setup_opencode_permissions_pilot_enable.py",
    "workspace_trust_contract.py",
    "config_data.json",
)
REQUIRED_TREES = ("templates", "skills/remote-long-running", "native")


def data_root() -> Path:
    override = os.environ.get("AGENT_TOOLCHAIN_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return (Path(os.environ["LOCALAPPDATA"]) / "agent-toolchain").resolve()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return (Path(xdg).expanduser() / "agent-toolchain").resolve()
    return (Path.home() / ".local" / "share" / "agent-toolchain").resolve()


def bin_dir() -> Path:
    override = os.environ.get("AGENT_TOOLCHAIN_BIN_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return (Path(os.environ["LOCALAPPDATA"]) / "agent-toolchain" / "bin").resolve()
    return (Path.home() / ".local" / "bin").resolve()


def _iter_contract_files(root: Path, required_files: tuple[str, ...], required_trees: tuple[str, ...]):
    for relative in required_files:
        path = root / relative
        if not path.is_file():
            raise RuntimeError(f"Missing bootstrap source file: {path}")
        yield relative.replace("\\", "/"), path
    for tree in required_trees:
        base = root / tree
        if not base.is_dir():
            raise RuntimeError(f"Missing bootstrap source directory: {base}")
        for path in sorted(base.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                yield path.relative_to(root).as_posix(), path


def _iter_source_files(root: Path):
    yield from _iter_contract_files(root, REQUIRED_FILES, REQUIRED_TREES)


def _fingerprint_files(files) -> str:
    digest = hashlib.sha256()
    for relative, path in files:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def source_fingerprint(root: Path) -> str:
    return _fingerprint_files(_iter_source_files(root))


def _legacy_v1_fingerprint(root: Path) -> str:
    return _fingerprint_files(_iter_contract_files(root, LEGACY_REQUIRED_FILES_V1, LEGACY_REQUIRED_TREES_V1))


def source_payload(root: Path) -> list[dict[str, str]]:
    payload: list[dict[str, str]] = []
    for relative, path in _iter_source_files(root):
        payload.append({"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return payload


def _payload_fingerprint(root: Path, payload: object) -> str | None:
    if not isinstance(payload, list) or not payload:
        return None
    digest = hashlib.sha256()
    seen: set[str] = set()
    try:
        for item in payload:
            if not isinstance(item, dict):
                return None
            relative = item.get("path")
            expected = item.get("sha256")
            if not isinstance(relative, str) or not isinstance(expected, str):
                return None
            if "\\" in relative or len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
                return None
            posix = PurePosixPath(relative)
            if posix.is_absolute() or not posix.parts or any(part in {"", ".", ".."} for part in posix.parts):
                return None
            normalized = posix.as_posix()
            if normalized in seen:
                return None
            seen.add(normalized)
            path = root.joinpath(*posix.parts)
            if path.is_symlink() or not path.is_file():
                return None
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != expected:
                return None
            digest.update(normalized.encode("utf-8"))
            digest.update(b"\0")
            digest.update(content)
            digest.update(b"\0")

        actual: set[str] = set()
        for path in root.rglob("*"):
            if "__pycache__" in path.parts:
                continue
            if path.is_symlink():
                return None
            if path.is_file():
                relative = path.relative_to(root).as_posix()
                if relative != CORE_MARKER:
                    actual.add(relative)
        if actual != seen:
            return None
    except OSError:
        return None
    return digest.hexdigest()


def _owned_core(core: Path) -> dict[str, object] | None:
    if core.is_symlink():
        return None
    try:
        data = json.loads((core / CORE_MARKER).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("owner") != "agent-toolchain":
        return None
    fingerprint = data.get("fingerprint")
    if not isinstance(fingerprint, str):
        return None
    payload = data.get("payload")
    if payload is not None:
        actual = _payload_fingerprint(core, payload)
    else:
        try:
            actual = _legacy_v1_fingerprint(core)
        except (OSError, RuntimeError):
            return None
    if actual != fingerprint:
        return None
    return data


def _entrypoint_path() -> Path:
    return bin_dir() / ("toolchainctl.exe" if os.name == "nt" else "toolchainctl")


def _console_stub() -> bytes:
    """Консольная заготовка distlib из комплекта Python, без сетевой установки."""
    import sysconfig
    import zipfile

    platform = sysconfig.get_platform().lower()
    stub = {"win32": "t32.exe", "win-amd64": "t64.exe", "win-arm64": "t64-arm.exe"}.get(platform)
    if not stub:
        raise RuntimeError(f"Нет консольного загрузчика для {platform}")
    # При обычном обновлении pip не заменяем работающий toolchainctl.exe.
    bundled = Path(sysconfig.get_path("stdlib")) / "ensurepip" / "_bundled"
    for wheel in sorted(bundled.glob("pip-*.whl"), reverse=True):
        try:
            with zipfile.ZipFile(wheel) as archive:
                return archive.read("pip/_vendor/distlib/" + stub)
        except (KeyError, zipfile.BadZipFile):
            continue
    for scheme in ("purelib", "platlib"):
        path = Path(sysconfig.get_path(scheme)) / "pip" / "_vendor" / "distlib" / stub
        if path.is_file():
            return path.read_bytes()
    raise RuntimeError("В составе Python не найден консольный загрузчик distlib из ensurepip или pip")


def windows_console(argv: list[str], *, core: bool = False, guard: bool = False) -> bytes:
    """Аргументы цели фиксируются в загрузчике. Командная оболочка не участвует."""
    import io
    import zipfile

    # Консоль доставляет Ctrl+C каждому процессу. Посредник ждёт результат
    # приложения, не посылая второе событие и не наследуя SIG_IGN в дочернем процессе.
    label = "opencode-guard" if guard else "windows-console"
    program = (
        f"# agent-toolchain:{label}:v1\n"
        "import os, signal, subprocess, sys\n"
        "signal.signal(signal.SIGINT, lambda *_: None)\n"
        + ("os.environ.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8')\n" if core else "")
        + f"rc = subprocess.call({argv!r} + sys.argv[1:])\n"
        "sys.exit(rc if rc < 2**31 else rc - 2**32)\n"
    )
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr(zipfile.ZipInfo("__main__.py"), program)

    return _console_stub() + f'#!"{sys.executable}" -I -B\n'.encode() + payload.getvalue()


def _entrypoint_bytes(core: Path, *, windows: bool | None = None) -> bytes:
    if (os.name == "nt" if windows is None else windows):
        return windows_console([sys.executable, "-B", str(core / "toolchainctl.py")], core=True)
    return _script_bytes(core, windows=False)


def _script_bytes(core: Path, *, windows: bool) -> bytes:
    tool = core / "toolchainctl.py"
    if windows:
        text = (
            f"@REM {ENTRYPOINT_MARKER}\r\n"
            "@echo off\r\n"
            "@setlocal\r\n"
            '@set "PYTHONUTF8=1"\r\n'
            '@set "PYTHONIOENCODING=utf-8"\r\n'
            f'@"{sys.executable}" -B "{tool}" %*\r\n'
            '@set "_AGENT_TOOLCHAIN_RC=%ERRORLEVEL%"\r\n'
            "@endlocal & exit /b %_AGENT_TOOLCHAIN_RC%\r\n"
        )
        # cmd.exe treats an UTF-8 BOM as part of the first command (for example "я╗┐@REM").
        # Явный вызов из старого пакета YC и обновление из уже запущенного .cmd.
        return text.encode("utf-8")
    text = (
        "#!/usr/bin/env bash\n"
        f"# {ENTRYPOINT_MARKER}\n"
        f'exec "{sys.executable}" -B "{tool}" "$@"\n'
    )
    return text.encode("utf-8")


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _entrypoint_owned(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    lines = text.splitlines()
    return len(lines) >= 2 and lines[1] == f"# {ENTRYPOINT_MARKER}"


def _windows_core_files(core: Path) -> dict[Path, bytes]:
    path = _entrypoint_path()
    return {path: _entrypoint_bytes(core), path.with_suffix(".cmd"): _script_bytes(core, windows=True)}


def _preflight_entrypoint(core: Path) -> None:
    path = _entrypoint_path()
    if os.name == "nt":
        for suffix in (".ps1", ".bat", ".com"):
            if os.path.lexists(path.with_suffix(suffix)):
                raise RuntimeError(f"Имя команды занято: {path.with_suffix(suffix)}")
        for entry, expected in _windows_core_files(core).items():
            if not os.path.lexists(entry):
                continue
            if entry.is_file() and not entry.is_symlink():
                current = entry.read_bytes()
                if current == expected or (entry.suffix == ".cmd" and current == b"\xef\xbb\xbf" + expected):
                    continue
            raise RuntimeError(f"Refusing to replace foreign toolchainctl entrypoint: {entry}")
        return
    if not _path_present(path):
        return
    desired = _entrypoint_bytes(core)
    try:
        current = path.read_bytes()
    except OSError:
        current = None
    if current == desired:
        return
    if not _entrypoint_owned(path):
        raise RuntimeError(f"Refusing to replace foreign toolchainctl entrypoint: {path}")


def _source_ref(source: Path, fingerprint: str) -> str | None:
    """Resolve provenance at publication, never at installed runtime startup."""
    supplied = os.environ.get("AGENT_TOOLCHAIN_UPDATE_REF")
    if supplied is not None and (len(supplied) != 40 or any(c not in "0123456789abcdef" for c in supplied)):
        raise RuntimeError("Invalid exact source ref supplied by the self-update caller")
    if not (source / ".git").exists():
        # Backward-compatible internal contract: self-update downloads the exact
        # GitHub SHA archive before invoking bootstrap. Not a user override flag.
        return supplied
    try:
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        def git(*args: str) -> str:
            cp = subprocess.run(["git", "-C", str(source), *args], env=env,
                                capture_output=True, check=True, timeout=10)
            return cp.stdout.decode("utf-8").strip()
        head = git("rev-parse", "HEAD")
        if len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
            raise ValueError("unsupported Git object identity")
        if Path(git("rev-parse", "--show-toplevel")).resolve() != source.resolve():
            raise ValueError("different Git root")
        if git("status", "--porcelain", "--untracked-files=all"):
            raise ValueError("dirty checkout")
        entries = git("ls-tree", "-rz", "--full-tree", head).split("\0")
        blobs = {}
        for entry in entries:
            if not entry:
                continue
            meta, relative = entry.split("\t", 1)
            mode, kind, sha = meta.split()
            if kind == "blob" and mode in {"100644", "100755"}:
                blobs[relative] = sha
        for relative, path in _iter_source_files(source):
            content = path.read_bytes()
            variants = [content]
            if b"\0" not in content:
                variants.append(content.replace(b"\r\n", b"\n"))
            hashes = {hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest() for raw in variants}
            if path.is_symlink() or blobs.get(relative) not in hashes:
                raise ValueError("payload does not match Git tree")
        if source_fingerprint(source) != fingerprint or git("rev-parse", "HEAD") != head:
            raise ValueError("source changed during provenance validation")
    except (OSError, ValueError, subprocess.SubprocessError):
        if supplied is not None:
            raise RuntimeError("Cannot prove supplied source ref against the local checkout")
        return None
    if supplied is not None and supplied != head:
        raise RuntimeError("Supplied source ref differs from the verified checkout HEAD")
    return head


def _copy_payload(source: Path, staging: Path, fingerprint: str, source_ref: str | None = None) -> None:
    for relative in REQUIRED_FILES:
        target = staging / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    for tree in REQUIRED_TREES:
        shutil.copytree(source / tree, staging / tree, dirs_exist_ok=False)

    staged_fingerprint = source_fingerprint(staging)
    if staged_fingerprint != fingerprint:
        raise RuntimeError("Bootstrap source changed while its managed core payload was being staged")

    marker = {
        "schema": 1,
        "owner": "agent-toolchain",
        "fingerprint": staged_fingerprint,
        "payload": source_payload(staging),
    }
    if source_ref is not None:
        marker["source_ref"] = source_ref
    (staging / CORE_MARKER).write_text(
        json.dumps(marker, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _validate_staged(staging: Path) -> None:
    for path in sorted(staging.glob("*.py")):
        py_compile.compile(str(path), doraise=True)


def _publish_core(source: Path, core: Path, fingerprint: str) -> tuple[bool, Path | None]:
    source_ref = _source_ref(source, fingerprint)
    core_present = core.exists() or core.is_symlink()
    current = _owned_core(core) if core_present else None
    if core_present and current is None:
        raise RuntimeError(f"Refusing to replace modified or unowned core directory: {core}")
    if current is not None and current.get("fingerprint") == fingerprint and current.get("source_ref") == source_ref:
        return False, None

    root = core.parent
    root.mkdir(parents=True, exist_ok=True)
    staging: Path | None = _new_staging(root)
    backup: Path | None = None
    try:
        _copy_payload(source, staging, fingerprint, source_ref)
        _validate_staged(staging)
        if core_present:
            backup = root / f"core.previous.{time.strftime('%Y%m%d%H%M%S')}.{os.getpid()}"
            if backup.exists() or backup.is_symlink():
                raise RuntimeError(f"Bootstrap backup path already exists: {backup}")
            os.replace(core, backup)
        try:
            os.replace(staging, core)
            staging = None
        except Exception:
            if backup is not None and backup.exists() and not core.exists():
                os.replace(backup, core)
                backup = None
            raise
        return True, backup
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _publish_entrypoint(core: Path) -> bool:
    path = _entrypoint_path()
    if os.name == "nt":
        _preflight_entrypoint(core)
        path.parent.mkdir(parents=True, exist_ok=True)
        changed = False
        for entry, desired in _windows_core_files(core).items():
            if os.path.lexists(entry):
                continue
            # В Windows rename не заменяет появившийся параллельно чужой файл.
            temporary = entry.with_name(".toolchain-" + uuid.uuid4().hex + ".tmp")
            stream = temporary.open("xb")
            try:
                with stream:
                    stream.write(desired)
                temporary.rename(entry)
                changed = True
            finally:
                temporary.unlink(missing_ok=True)
        _preflight_entrypoint(core)
        return changed
    desired = _entrypoint_bytes(core)
    if _path_present(path):
        try:
            current = path.read_bytes()
        except OSError:
            current = None
        if current == desired:
            return False
        if not _entrypoint_owned(path):
            raise RuntimeError(f"Refusing to replace foreign toolchainctl entrypoint: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    if _path_present(temporary):
        raise RuntimeError(f"Temporary toolchainctl entrypoint already exists: {temporary}")
    try:
        temporary.write_bytes(desired)
        if os.name != "nt":
            temporary.chmod(0o755)
        os.replace(temporary, path)
    finally:
        if _path_present(temporary):
            temporary.unlink(missing_ok=True)
    return True


def _new_staging(root: Path) -> Path:
    if os.name != "nt":
        return Path(tempfile.mkdtemp(prefix=".core.tmp-", dir=str(root)))
    # Python 3.13+ mkdir(0700), used by mkdtemp, installs a protected DACL.
    # A rename preserves it. New Windows core directories must inherit from
    # their target parent; never change ACLs of an existing object.
    staging = root / (".core.tmp-" + uuid.uuid4().hex)
    staging.mkdir(mode=0o777, exist_ok=False)
    return staging


def _validate_published(core: Path, fingerprint: str) -> None:
    marker = _owned_core(core)
    if marker is None or marker.get("fingerprint") != fingerprint:
        raise RuntimeError(f"Published core/marker is unreadable or differs from the expected payload: {core}")
    entry = _entrypoint_path()
    if entry.is_symlink() or entry.read_bytes() != _entrypoint_bytes(core):
        raise RuntimeError(f"Published entrypoint differs from its expected target: {entry}")
    # Execute the actual public command, not Python from the source checkout.
    completed = subprocess.run(
        [str(entry), "--bootstrap-access-check"], cwd=core.parent,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"Published entrypoint cannot validate core access (exit {completed.returncode}): {entry}")
    try:
        evidence = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise RuntimeError("Published entrypoint returned invalid access evidence") from exc
    if not isinstance(evidence, dict) or evidence.get("core") != str(core.resolve()) or evidence.get("fingerprint") != fingerprint:
        raise RuntimeError("Published entrypoint did not execute the expected core")
    if evidence.get("non_elevated") is not True:
        raise RuntimeError(
            "Ordinary-user access is not verified from an elevated/root process. "
            "Run bootstrap again as the intended non-elevated user with the same target paths; "
            "do not repair ACLs automatically."
        )


def _report_resolution() -> None:
    entry = _entrypoint_path()
    resolved = shutil.which("toolchainctl")
    if resolved and Path(resolved).resolve(strict=False) == entry.resolve(strict=False):
        print(f"up-to-date        toolchainctl command resolution  {resolved}")
    else:
        print(
            f"outdated          toolchainctl command resolution  MANUAL ACTION REQUIRED: run {entry} apply once; "
            f"that command will reconcile supported PATH activation. Until then use the absolute command {entry}"
        )


def main(argv: Sequence[str] = ()) -> int:
    if argv:
        if len(argv) == 1 and argv[0] in ("-h", "--help"):
            print("Usage: bootstrap_core.py [-h | --help]")
            print("Run without arguments to install or update the agent-toolchain core.")
            return 0
        print("Unexpected bootstrap arguments. Use --help for usage.", file=sys.stderr)
        return 2

    # Keep help and argument errors from creating a bytecode cache in the checkout.
    from core_identity import emit_identity, read_identity

    emit_identity("agent-toolchain-bootstrap", read_identity(SOURCE_ROOT))
    if sys.version_info < (3, 10):
        print("agent-toolchain requires Python 3.10+ for its stdlib-only core.", file=sys.stderr)
        return 2
    core = data_root() / "core"
    try:
        fingerprint = source_fingerprint(SOURCE_ROOT)
        _preflight_entrypoint(core)
        core_changed, backup = _publish_core(SOURCE_ROOT, core, fingerprint)
        entry_changed = _publish_entrypoint(core)
    except (OSError, RuntimeError, py_compile.PyCompileError) as exc:
        print(f"modified/conflict  agent-toolchain bootstrap  {exc}", file=sys.stderr)
        return 2

    try:
        _validate_published(core, fingerprint)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"failed            agent-toolchain core access  {exc}", file=sys.stderr)
        print("info              Published paths retained for read-only diagnosis; ACLs were not repaired.", file=sys.stderr)
        if backup is not None:
            print(f"info              previous managed core retained  {backup}", file=sys.stderr)
        return 2

    print(("configured" if core_changed else "up-to-date").ljust(18) + f"agent-toolchain core  {core}")
    print(("configured" if entry_changed else "up-to-date").ljust(18) + f"toolchainctl entrypoint  {_entrypoint_path()}")
    if backup is not None:
        print(f"info              previous managed core retained  {backup}")
    _report_resolution()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
