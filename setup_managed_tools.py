"""Exact-ref ToolSpec deployment for agent-toolchain managed CLI tools."""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from setup_lib import (
    Reporter,
    STATE_CONFIGURED,
    STATE_CONFLICT,
    STATE_FAILED,
    STATE_INFO,
    STATE_MISSING,
    STATE_OK,
    STATE_OUTDATED,
    STATE_SKIPPED,
    atomic_write,
    data_root,
    public_bin_dir,
    run,
)
from setup_tools import ToolSpec
from core_identity import BUNDLED_IDENTITY, read_identity

_RUNTIME_MARKER = ".agent-toolchain-managed-tool.json"
_ENTRYPOINT_MARKER = "agent-toolchain:managed-entrypoint:v1"


def platform_name() -> str:
    return "windows" if os.name == "nt" else "linux"


def _is_commit_sha(value: str | None) -> bool:
    return bool(
        value
        and len(value) == 40
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _venv_command(venv: Path, command: str) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / f"{command}.exe"
    return venv / "bin" / command


def _go_command(release: Path, command: str) -> Path:
    return release / (f"{command}.exe" if os.name == "nt" else command)


def _release_dir(spec: ToolSpec) -> Path:
    ref = spec.ref.lower() if spec.ref else "builtin"
    if spec.runtime == "python-builtin":
        ref = f"builtin-{_builtin_fingerprint(spec)}"
    return data_root() / "tools" / spec.name / "releases" / ref


def _marker_path(release: Path) -> Path:
    return release / _RUNTIME_MARKER


def _marker_payload(spec: ToolSpec) -> dict[str, object]:
    release = _release_dir(spec) if spec.runtime == "python-builtin" else None
    result = {
        "schema": 1,
        "owner": "agent-toolchain",
        "tool": spec.name,
        "repo": spec.repo,
        "source_ref": spec.ref.lower() if spec.ref else None,
        "runtime": spec.runtime,
        "payload_sha256": release.name.removeprefix("builtin-") if release else None,
    }

    if spec.name == "proxy-tools" and spec.runtime == "python-builtin":
        result["core_identity"] = read_identity(Path(__file__).resolve().parent)
    return result


def _canonical_text_payload(path: Path) -> bytes:
    # Text-mode reading normalizes CRLF/CR to LF. utf-8-sig also strips a historical BOM.
    # Builtin release identity therefore depends on source content, not checkout line endings.
    return path.read_text(encoding="utf-8-sig").encode("utf-8")


def _builtin_payload(spec: ToolSpec) -> dict[str, bytes]:
    source_dir = Path(__file__).resolve().parent
    source = source_dir / f"{spec.module}.py"
    payload = {f"{spec.module}.py": _canonical_text_payload(source)}
    if spec.name == "proxy-tools":
        for dependency in ("setup_inventory.py", "setup_external_updates.py", "setup_lib.py", "core_identity.py", "opencode_legacy.py", "opencode_winlock.py",
                           "project_profile_launch.py", "toolchain_state.py", "setup_workspace_trust.py",
                           "workspace_trust_contract.py", "setup_manifest.py"):
            payload[dependency] = _canonical_text_payload(source_dir / dependency)
        payload[BUNDLED_IDENTITY] = (json.dumps(read_identity(source_dir), sort_keys=True) + "\n").encode("utf-8")
    for command in spec.entrypoints:
        dispatch = (
            'from proxy_tools import launch\nraise SystemExit(launch("opencode", _sys.argv[1:], guarded=True))\n'
            if spec.name == "proxy-tools" and command == "opencode" else
            f'from {spec.module} import main\nraise SystemExit(main(["{command.removesuffix("-proxied")}", *_sys.argv[1:]]))\n'
        )
        script = "#!/usr/bin/env python3\nimport sys as _sys\n_sys.dont_write_bytecode = True\n" + dispatch
        payload[f"{command}.py"] = script.encode("utf-8")
    return payload


def _builtin_fingerprint(spec: ToolSpec) -> str:
    digest = hashlib.sha256()
    for relative, content in sorted(_builtin_payload(spec).items()):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()


def _builtin_release_payload_matches(release: Path, spec: ToolSpec) -> bool:
    desired = _builtin_payload(spec)
    expected_files = set(desired) | {_RUNTIME_MARKER}
    required_exec = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    try:
        actual_files: set[str] = set()
        for path in release.rglob("*"):
            if path.is_symlink():
                return False
            if path.is_file():
                actual_files.add(path.relative_to(release).as_posix())
        if actual_files != expected_files:
            return False
        for relative, content in desired.items():
            target = release / relative
            if target.read_bytes() != content:
                return False
            if os.name != "nt" and relative in {f"{cmd}.py" for cmd in spec.entrypoints}:
                if target.stat().st_mode & required_exec != required_exec:
                    return False
    except OSError:
        return False
    return True


def _owned_release(release: Path, spec: ToolSpec) -> bool:
    if release.is_symlink():
        return False
    try:
        data = json.loads(_marker_path(release).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    base_owned = (
        isinstance(data, dict)
        and data.get("schema") == 1
        and data.get("owner") == "agent-toolchain"
        and data.get("tool") == spec.name
        and data.get("repo") == spec.repo
        and data.get("source_ref") == (spec.ref.lower() if spec.ref else None)
        and data.get("runtime") == spec.runtime
    )
    if not base_owned:
        return False
    if spec.runtime == "go-binary":
        binary = _go_command(release, spec.entrypoints[0])
        try:
            files = {p.name for p in release.iterdir() if p.is_file() and not p.is_symlink()}
            if files != {_RUNTIME_MARKER, binary.name} or any(p.is_symlink() or not p.is_file() for p in release.iterdir()):
                return False
            if os.name != "nt" and not binary.stat().st_mode & stat.S_IXUSR:
                return False
            digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        except OSError:
            return False
        return data == {**_marker_payload(spec), "binary_sha256": digest}
    if spec.runtime != "python-builtin":
        return True
    desired_fingerprint = _builtin_fingerprint(spec)
    return (
        data == _marker_payload(spec)
        and data.get("payload_sha256") == desired_fingerprint
        and release.name == f"builtin-{desired_fingerprint}"
        and _builtin_release_payload_matches(release, spec)
    )


def _validate_supported_spec(spec: ToolSpec) -> str | None:
    if platform_name() not in spec.platforms:
        return None
    if spec.source == "builtin" and spec.runtime == "python-builtin" and spec.update_policy == "bundled-with-setup":
        if len(spec.entrypoints) < 1 or not spec.module:
            return "builtin Python tool requires module and entrypoints"
        return None
    if spec.source == "git" and spec.runtime == "go-binary" and spec.update_policy == "pinned-tested":
        if not spec.repo or not _is_commit_sha(spec.ref) or len(spec.entrypoints) != 1:
            return "Go binary requires a repository, exact 40-hex commit and one public command"
        if spec.name != "tunnelctl" or spec.entrypoints != ("tunnelctl",) or len(spec.health_contract) != 1 or spec.health_contract[0].argv != ("tunnelctl", "--version"):
            return "current Go binary deployer supports tunnelctl --version health only"
        return None
    if spec.source != "git" or spec.runtime != "python-venv" or spec.update_policy != "pinned-tested":
        return (
            "current managed-tool deployer supports only source=git, runtime=python-venv, "
            "update_policy=pinned-tested"
        )
    if not spec.repo or not _is_commit_sha(spec.ref):
        return "exact-ref Python tool requires repository and an immutable 40-hex commit ref"
    if len(spec.entrypoints) != 1:
        return "current Python tool deployer requires exactly one public entrypoint"
    for check in spec.health_contract:
        if not check.argv or check.argv[0] not in spec.entrypoints:
            return "each health command must start with a ToolSpec-declared entrypoint"
    return None


def _venv_prerequisite(python_exe: str) -> tuple[bool, str]:
    cp = run([
        python_exe,
        "-B",
        "-c",
        "import ensurepip, venv; import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
    ])
    return cp.returncode == 0, cp.stdout.strip() or "unknown"


def _health(spec: ToolSpec, release: Path) -> tuple[bool, str]:
    venv = release / "venv"
    details: list[str] = []
    for check in spec.health_contract:
        internal = _venv_command(venv, check.argv[0])
        if not internal.is_file():
            return False, f"expected installed entrypoint is missing: {internal}"
        cp = run([str(internal), *check.argv[1:]])
        if cp.returncode != 0:
            tail = (cp.stderr or cp.stdout).strip()[-300:]
            return False, f"{' '.join(check.argv)} failed: {tail or 'exit ' + str(cp.returncode)}"
        text = cp.stdout.strip()
        if text:
            details.append(text.splitlines()[0])
    return True, "; ".join(details) or "runtime checks passed"


def _health_go(spec: ToolSpec, release: Path) -> tuple[bool, str]:
    binary = _go_command(release, spec.entrypoints[0])
    if not binary.is_file():
        return False, f"expected installed binary is missing: {binary}"
    details = []
    for check in spec.health_contract:
        try:
            cp = run([str(binary), *check.argv[1:]], timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"installed binary health failed: {exc}"
        if cp.returncode != 0 or not cp.stdout.strip().startswith("tunnelctl "):
            return False, f"installed binary version failed: {(cp.stderr or cp.stdout).strip()[-240:]}"
        details.append(cp.stdout.strip().splitlines()[0])
    ssh = shutil.which("ssh")
    if not ssh:
        return False, "OpenSSH client is required to run tunnelctl"
    try:
        cp = run([ssh, "-V"], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"OpenSSH client failed: {exc}"
    if cp.returncode != 0:
        return False, f"OpenSSH client failed: {(cp.stderr or cp.stdout).strip()[-240:]}"
    return True, "; ".join(details) + "; OpenSSH client available"


def _install_go_release(spec: ToolSpec, reporter: Reporter) -> Path | None:
    release = _release_dir(spec)
    if release.exists() or release.is_symlink():
        if _owned_release(release, spec):
            return release
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, f"runtime path exists but ownership is not proven: {release}")
        return None
    git, go = shutil.which("git"), shutil.which("go")
    if not git or not go:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, "Git and Go 1.22+ are required to build exact-ref tunnelctl source. MANUAL ACTION REQUIRED: on Ubuntu/Debian run toolchainctl apply --install-needed (or install git, golang-go and openssh-client manually)")
        return None
    try:
        version = run([go, "version"], timeout=10)
        if version.returncode != 0:
            raise ValueError("Go compiler did not respond successfully")
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, f"Go compiler prerequisite failed: {exc}")
        return None
    try:
        release.parent.mkdir(parents=True, exist_ok=True)
        release.mkdir()
    except FileExistsError:
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, f"runtime path appeared concurrently: {release}")
        return None
    except OSError as exc:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, f"cannot create runtime path: {exc}")
        return None
    complete = False
    try:
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-go-source-") as temporary:
            source = Path(temporary) / "source"
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GOTOOLCHAIN": "local", "GOWORK": "off", "CGO_ENABLED": "0"}
            clone = run([git, "clone", "--no-checkout", "--", spec.repo, str(source)], env=env, timeout=120)
            if clone.returncode != 0:
                raise ValueError("source clone failed: " + clone.stderr.strip()[-300:])
            checkout = run([git, "-C", str(source), "checkout", "--detach", spec.ref], env=env, timeout=60)
            if checkout.returncode != 0:
                raise ValueError("exact-ref checkout failed: " + checkout.stderr.strip()[-300:])
            head = run([git, "-C", str(source), "rev-parse", "HEAD"], env=env, timeout=10)
            if head.returncode != 0 or head.stdout.strip().lower() != spec.ref.lower():
                raise ValueError("source checkout HEAD does not match exact ToolSpec ref")
            binary = _go_command(release, spec.entrypoints[0])
            build = run([go, "build", "-trimpath", "-buildvcs=false", "-o", str(binary), "./cmd/tunnelctl"], cwd=source, env=env, timeout=300)
            if build.returncode != 0:
                raise ValueError("Go build failed: " + build.stderr.strip()[-400:])
        ok, detail = _health_go(spec, release)
        if not ok:
            raise ValueError("new binary failed health: " + detail)
        marker = {**_marker_payload(spec), "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
        atomic_write(_marker_path(release), (json.dumps(marker, sort_keys=True) + "\n").encode("utf-8"))
        complete = True
        reporter.add(f"{spec.name} runtime", STATE_CONFIGURED, f"built exact-ref Go binary {spec.ref[:12]}: {release}")
        return release
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, str(exc))
        return None
    finally:
        if not complete and release.exists() and not release.is_symlink():
            shutil.rmtree(release, ignore_errors=True)


def _pip_source(spec: ToolSpec) -> str:
    assert spec.repo is not None and spec.ref is not None
    repo = spec.repo
    if repo.endswith(".git"):
        return f"git+{repo}@{spec.ref}"
    return f"git+{repo}.git@{spec.ref}"


def _install_release(spec: ToolSpec, python_exe: str, reporter: Reporter) -> Path | None:
    release = _release_dir(spec)
    if release.exists() or release.is_symlink():
        if _owned_release(release, spec):
            return release
        reporter.add(
            f"{spec.name} runtime",
            STATE_CONFLICT,
            f"target runtime path exists but ownership is not proven: {release}",
        )
        return None

    prerequisite_ok, version = _venv_prerequisite(python_exe)
    if not prerequisite_ok:
        reporter.add(
            f"{spec.name} runtime",
            STATE_FAILED,
            f"base Python {version} cannot create an isolated venv/ensurepip runtime. MANUAL ACTION REQUIRED: on Ubuntu/Debian run sudo apt-get update && sudo apt-get install -y python3-venv, or run toolchainctl apply --install-needed",
        )
        return None
    if not shutil.which("git"):
        reporter.add(
            f"{spec.name} runtime",
            STATE_FAILED,
            "Git is required to install the exact repository ref. MANUAL ACTION REQUIRED: on Ubuntu/Debian run sudo apt-get install -y git, or run toolchainctl apply --install-needed",
        )
        return None

    releases = release.parent
    try:
        releases.mkdir(parents=True, exist_ok=True)
        release.mkdir()
    except FileExistsError:
        if _owned_release(release, spec):
            return release
        reporter.add(
            f"{spec.name} runtime",
            STATE_CONFLICT,
            f"runtime path appeared concurrently and ownership is not proven: {release}",
        )
        return None
    except OSError as exc:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, f"cannot create runtime path {release}: {exc}")
        return None

    complete = False
    try:
        # A Python venv is not relocatable: POSIX console-script shebangs and some
        # Windows launchers embed the interpreter path. Build directly at the final
        # immutable release path, then remove this exact same-run directory on failure.
        venv = release / "venv"
        create = run([python_exe, "-B", "-m", "venv", str(venv)])
        if create.returncode != 0:
            reporter.add(
                f"{spec.name} runtime",
                STATE_FAILED,
                "failed to create isolated venv: " + create.stderr.strip()[-400:],
            )
            return None

        runtime_python = _venv_python(venv)
        install = run([
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            _pip_source(spec),
        ])
        if install.returncode != 0:
            reporter.add(
                f"{spec.name} runtime",
                STATE_FAILED,
                "exact-ref package installation failed: " + install.stderr.strip()[-400:],
            )
            return None

        ok, detail = _health(spec, release)
        if not ok:
            reporter.add(
                f"{spec.name} runtime",
                STATE_FAILED,
                "new isolated runtime failed health validation: " + detail,
            )
            return None

        marker = json.dumps(_marker_payload(spec), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        try:
            atomic_write(_marker_path(release), marker.encode("utf-8"))
        except OSError as exc:
            reporter.add(
                f"{spec.name} runtime",
                STATE_FAILED,
                f"runtime passed health validation but ownership marker could not be written: {exc}",
            )
            return None

        complete = True
        reporter.add(
            f"{spec.name} runtime",
            STATE_CONFIGURED,
            f"installed exact-ref non-editable runtime {spec.ref[:12]} from {spec.repo}: {release}",
        )
        return release
    finally:
        if not complete and release.exists() and not release.is_symlink():
            shutil.rmtree(release, ignore_errors=True)


def _public_entrypoint(spec: ToolSpec, command: str) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    return public_bin_dir() / f"{command}{suffix}"


def _render_windows_entrypoint(spec: ToolSpec, target: Path, *, legacy_bom: bool = False) -> bytes:
    if spec.runtime == "python-builtin":
        text = (f"@REM {_ENTRYPOINT_MARKER}:{spec.name}\r\n@echo off\r\n"
                f'@"{sys.executable}" "{target}" %*\r\n')
    else:
        text = (
            f"@REM {_ENTRYPOINT_MARKER}:{spec.name}\r\n"
            "@echo off\r\n"
            f'@"{target}" %*\r\n'
        )
    return text.encode("utf-8-sig" if legacy_bom else "utf-8")


def _previous_entrypoint(previous: Any, command: str) -> tuple[Path, Path] | None:
    if not isinstance(previous, dict):
        return None
    entries = previous.get("entrypoints")
    if not isinstance(entries, dict):
        return None
    item = entries.get(command)
    if not isinstance(item, dict):
        return None
    public = item.get("public_path")
    target = item.get("target")
    if not isinstance(public, str) or not isinstance(target, str):
        return None
    # public path is compared semantically, but target spelling is part of the exact
    # Windows .cmd bytes originally recorded by _manifest_record and must be preserved.
    return Path(public).resolve(strict=False), Path(target)


def _current_entrypoint_is_owned(spec: ToolSpec, command: str, public: Path, previous: Any) -> bool:
    previous_paths = _previous_entrypoint(previous, command)
    if previous_paths is None or previous_paths[0] != public.resolve(strict=False):
        return False
    old_target = previous_paths[1]
    if os.name == "nt":
        try:
            if public.is_symlink() or not public.is_file():
                return False
            current = public.read_bytes()
            if public.suffix.lower() == ".exe":
                return current == _windows_image(spec, old_target)
            return current in {
                _render_windows_entrypoint(spec, old_target),
                _render_windows_entrypoint(spec, old_target, legacy_bom=True),
            }
        except OSError:
            return False
    if not public.is_symlink():
        return False
    try:
        return public.resolve(strict=False) == old_target.resolve(strict=False)
    except OSError:
        return False


def _entrypoint_matches_desired(spec: ToolSpec, public: Path, target: Path) -> bool:
    if os.name == "nt":
        try:
            if public.is_symlink() or not public.is_file():
                return False
            if public.suffix.lower() == ".exe":
                return public.read_bytes() == _windows_image(spec, target)
            return public.read_bytes() == _render_windows_entrypoint(spec, target)
        except OSError:
            return False
    if not public.is_symlink():
        return False
    try:
        return public.resolve(strict=False) == target.resolve(strict=False)
    except OSError:
        return False


def _windows_image(spec: ToolSpec, target: Path) -> bytes:
    from bootstrap_core import windows_console

    argv = [str(target)]
    if spec.runtime == "python-builtin":
        argv = [sys.executable, "-B", str(target)]
    return windows_console(argv)


def _windows_publish(public: Path, image: bytes, old: bytes | None) -> None:
    from opencode_winlock import replace_open_file

    public.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=public.parent, delete=False) as stream:
        stage = Path(stream.name)
        stream.write(image)
    try:
        if old is None:
            # В Windows rename отказывает, если место уже занято.
            stage.rename(public)
        else:
            displaced = stage.with_suffix(".previous")
            if os.path.lexists(displaced) or public.is_symlink() or public.read_bytes() != old:
                raise RuntimeError(f"Файл изменился перед публикацией: {public}")
            # Сохранить запущенный образ при переключении на новую версию.
            replace_open_file(stage, public, displaced)
            if displaced.is_symlink() or displaced.read_bytes() != old:
                raise RuntimeError(f"Во время замены файл изменился, предыдущая копия: {displaced}")
            try:
                displaced.unlink()
            except PermissionError:
                # Отображённый в память образ можно удалить после выхода приложения.
                pass
        if public.is_symlink() or public.read_bytes() != image:
            raise RuntimeError(f"Не удалось подтвердить опубликованный файл: {public}")
    finally:
        stage.unlink(missing_ok=True)


def _interrupted_publication(spec: ToolSpec, command: str, current: bytes) -> bool:
    """После сбоя до сохранения manifest ветка уже могла уйти вперёд."""
    import dataclasses
    releases = _release_dir(spec).parent
    if not releases.is_dir():
        return False
    for release in releases.iterdir():
        if release.is_symlink() or not release.is_dir():
            continue
        if spec.runtime == "python-builtin":
            if not release.name.startswith("builtin-"):
                continue
            target = release / f"{command}.py"
        elif not _is_commit_sha(release.name):
            continue
        elif spec.runtime == "python-venv":
            target = _venv_command(release / "venv", command)
        else:
            target = _go_command(release, command)
        if target.is_symlink() or not target.is_file() or current != _windows_image(spec, target):
            continue
        if spec.runtime != "python-builtin":
            return _owned_release(release, dataclasses.replace(spec, ref=release.name))
        # У старой встроенной версии иной набор файлов. Сверяем запись и
        # воспроизводим отпечаток фактической поставки по всем её файлам.
        try:
            marker = json.loads(_marker_path(release).read_bytes())
        except (ValueError, OSError):
            return False
        digest = hashlib.sha256()
        for path in sorted(release.iterdir()):
            if path.is_symlink() or not path.is_file():
                return False
            if path.name != _RUNTIME_MARKER:
                digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        return (isinstance(marker, dict) and marker.get("owner") == "agent-toolchain"
                and marker.get("tool") == spec.name and marker.get("runtime") == spec.runtime
                and marker.get("payload_sha256") == digest.hexdigest()
                and release.name == "builtin-" + digest.hexdigest())
    return False


def _retire_cmd(legacy: Path, spec: ToolSpec, command: str, previous: Any) -> None:
    """Сверить фактически снятый с прежнего пути файл, а не только результат preflight."""
    import uuid

    paths = _previous_entrypoint(previous, command)
    if not paths or paths[0] != legacy.resolve():
        raise RuntimeError(f"Не подтверждён путь прежней команды: {legacy}")
    captured = legacy.with_name(f".{legacy.name}-{uuid.uuid4().hex}.previous")
    legacy.rename(captured)
    try:
        if captured.is_file() and not captured.is_symlink() and captured.read_bytes() in {
                _render_windows_entrypoint(spec, paths[1]),
                _render_windows_entrypoint(spec, paths[1], legacy_bom=True)}:
            captured.unlink()
            return
    except OSError:
        pass
    try:
        # Windows не разрешает rename поверх появившегося файла.
        captured.rename(legacy)
    except OSError as exc:
        raise RuntimeError(f"Не удалось вернуть прежнюю команду, файл сохранён: {captured}") from exc
    raise RuntimeError(f"Прежняя команда изменилась или занята, файл сохранён: {legacy}")


def _windows_entrypoint(spec: ToolSpec, command: str, target: Path, public: Path,
                        previous: Any, reporter: Reporter, check: bool, npm: bool) -> tuple[bool, bool]:
    component = f"{spec.name} entrypoint"
    legacy = public.with_suffix(".cmd")
    try:
        for ext in ((".com", ".bat") if npm else (".com", ".bat", ".ps1")):
            if os.path.lexists(public.with_suffix(ext)):
                raise RuntimeError(f"Имя команды занято: {public.with_suffix(ext)}")
        migrate = not npm and os.path.lexists(legacy)
        if migrate and (legacy.is_symlink() or not legacy.is_file() or
                        not _current_entrypoint_is_owned(spec, command, legacy, previous)):
            raise RuntimeError(f"Не подтверждена принадлежность прежней команды: {legacy}")
        image = _windows_image(spec, target)
        current = None
        if os.path.lexists(public):
            if public.is_symlink() or not public.is_file():
                raise RuntimeError(f"Имя команды занято: {public}")
            current = public.read_bytes()
            if current != image:
                prior = _previous_entrypoint(previous, command)
                owned = prior and prior[0] == public.resolve() and current == _windows_image(spec, prior[1])
                if not owned and not _interrupted_publication(spec, command, current):
                    raise RuntimeError(f"Сохранён посторонний или изменённый файл: {public}")
        if current == image and not migrate:
            reporter.add(component, STATE_OK, f"{public} -> {target}")
            return True, False
        if check:
            reporter.add(component, STATE_OUTDATED if current or migrate else STATE_MISSING,
                         f"toolchainctl apply опубликует {public} -> {target}")
            return False, False
        if current != image:
            _windows_publish(public, image, current)
        if migrate:
            # Повторный apply после прерывания между публикацией и удалением .cmd.
            _retire_cmd(legacy, spec, command, previous)
        reporter.add(component, STATE_CONFIGURED, f"{public} -> {target}")
        return True, True
    except (OSError, RuntimeError) as exc:
        reporter.add(component, STATE_CONFLICT, str(exc))
        return False, False


def _reconcile_entrypoint(
    spec: ToolSpec,
    command: str,
    target: Path,
    previous: Any,
    reporter: Reporter,
    check: bool,
    *,
    npm: bool = False,
) -> tuple[bool, bool]:
    public = _public_entrypoint(spec, command)
    if os.name == "nt":
        return _windows_entrypoint(spec, command, target, public, previous, reporter, check, npm)
    exists = public.exists() or public.is_symlink()
    if exists and _entrypoint_matches_desired(spec, public, target):
        reporter.add(f"{spec.name} entrypoint", STATE_OK, f"{public} -> {target}")
        return True, False
    if exists and not _current_entrypoint_is_owned(spec, command, public, previous):
        reporter.add(
            f"{spec.name} entrypoint",
            STATE_CONFLICT,
            f"existing public command is not proven owned by agent-toolchain and was preserved: {public}",
        )
        return False, False
    if check:
        reporter.add(
            f"{spec.name} entrypoint",
            STATE_OUTDATED if exists else STATE_MISSING,
            f"toolchainctl apply will publish managed command {public} -> {target}",
        )
        return False, False

    public.parent.mkdir(parents=True, exist_ok=True)
    temporary = public.with_name(public.name + f".tmp-{os.getpid()}")
    if temporary.exists() or temporary.is_symlink():
        reporter.add(
            f"{spec.name} entrypoint",
            STATE_FAILED,
            f"temporary entrypoint path already exists: {temporary}",
        )
        return False, False
    try:
        os.symlink(str(target), str(temporary))
        os.replace(temporary, public)
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink(missing_ok=True)
    reporter.add(f"{spec.name} entrypoint", STATE_CONFIGURED, f"published {public} -> {target}")
    return True, True


def _report_resolution(spec: ToolSpec, command: str, target: Path, reporter: Reporter) -> None:
    public = _public_entrypoint(spec, command)
    resolved = shutil.which(command)
    if not resolved:
        reporter.add(
            f"{spec.name} command resolution",
            STATE_OUTDATED,
            f"MANUAL ACTION REQUIRED: add {public.parent} to PATH (or start a new login shell after PATH activation); expected command: {public}",
        )
        return
    candidate = Path(resolved).resolve(strict=False)
    acceptable = {public.resolve(strict=False), target.resolve(strict=False)}
    if candidate in acceptable:
        reporter.add(f"{spec.name} command resolution", STATE_OK, f"{command} -> {resolved}")
    else:
        reporter.add(
            f"{spec.name} command resolution",
            STATE_CONFLICT,
            f"PATH resolves {command} to foreign/shadowing executable {resolved}; managed command is {public}",
        )


def _check_opencode_guard(spec: ToolSpec, target: Path, reporter: Reporter, check: bool, manifest: dict) -> bool:
    from opencode_legacy import reconcile_installation
    from setup_inventory import OpenCodeNotInstalled, raw_opencode_target
    from opencode_winlock import explain_guard_file_error

    public = _public_entrypoint(spec, "opencode")
    # Report the inherited command resolution. A change to the registry,
    # .bashrc, or this process's PATH cannot change the invoking shell.
    resolved = shutil.which("opencode")
    vendor = public
    try:
        candidate, argv = raw_opencode_target()
        vendor = Path(argv[-1])
        if reconcile_installation(vendor, check=check):
            reporter.add("защита opencode", STATE_CONFIGURED, f"защищён прежний путь запуска: {vendor}")
    except OpenCodeNotInstalled as exc:
        from setup_opencode_npm_fresh import locate, reconcile_recorded
        npm = shutil.which("npm")
        if npm:
            try:
                layout = locate(npm, runner=run)
            except (OSError, ValueError):
                layout = None  # The core phase handles eligibility for a fresh install.
            if layout and os.path.lexists(layout.receipt) and not os.path.lexists(layout.intent):
                try:
                    version, changed = reconcile_recorded(layout, check=check)
                except (OSError, ValueError) as error:
                    reporter.add("защита opencode", STATE_CONFLICT, str(error))
                    return False
                reporter.add("защита opencode", STATE_CONFIGURED if changed else STATE_OK,
                             f"проверен guard @opencode/cli@{version}: {layout.vendor}")
                reporter.add("OpenCode PATH", STATE_INFO, f"каталог {layout.command.parent} отсутствует в PATH этой оболочки")
                return True
        reporter.add("защита opencode", STATE_MISSING, str(exc))
        return False
    except OSError as exc:
        # On a failed rename Windows supplies the (nonexistent) destination as
        # filename2. Restart Manager must inspect the existing original image.
        reporter.add("защита opencode", STATE_CONFLICT, explain_guard_file_error(vendor, exc))
        return False
    except ValueError as exc:
        reporter.add("защита opencode", STATE_CONFLICT, f"защита не готова: {exc}; opencode -> {resolved}; ожидается {public}")
        return False
    accepted = {public.resolve(), target.resolve(), candidate}
    if os.name == "nt":
        legacy = public.with_suffix(".cmd")
        previous = manifest.get("managed_tools", {}).get(spec.name)
        if _current_entrypoint_is_owned(spec, "opencode", legacy, previous):
            accepted.add(legacy.resolve())
    if not resolved or Path(resolved).resolve() not in accepted:
        reporter.add("защита opencode", STATE_CONFLICT,
                     f"защита не активна: opencode -> {resolved}; ожидается {public}. "
                     f"До проверки в новом терминале запускайте обёртку по полному пути: {public}.")
        return False
    reporter.add("защита opencode", STATE_OK, f"{resolved} через прокси; защищён прежний путь: {vendor}")
    return True


def _prefer_windows_opencode(public: Path, manifest: dict, reporter: Reporter, check: bool) -> None:
    """Сместить только подтверждённый каталог команд перед проверенным npm."""
    from setup_path import PathOwnershipError, promote_owned_public_bin_before

    resolved = shutil.which("opencode")
    if not resolved or Path(resolved).suffix.lower() != ".cmd":
        return
    if not check and manifest.get("managed_path_entries", {}).get("agent-toolchain-bin"):
        try:
            if promote_owned_public_bin_before(manifest, Path(resolved).parent):
                reporter.add("OpenCode PATH", STATE_CONFIGURED, f"Откройте новый терминал для запуска {public}")
                return
        except PathOwnershipError as exc:
            reporter.add("OpenCode PATH", STATE_OUTDATED, str(exc))
    reporter.add("OpenCode PATH", STATE_OUTDATED,
                 f"Команда запускает {resolved}. Для Ctrl+C без запроса используйте {public} или поставьте его каталог раньше в PATH.")


def _npm_owns_public_slot(public: Path) -> bool | str:
    """Keep a verified npm shim, or reserve npm's empty slot on fresh install.

    An uncertain npm prefix is a conflict, not permission to publish into its slot.
    """
    from setup_inventory import OpenCodeNotInstalled, raw_opencode_target
    try:
        candidate, argv = raw_opencode_target()
        return (os.path.lexists(public) and public.resolve() == candidate and
                any(p.parts[-3:] == ("node_modules", "@opencode", "cli") for p in Path(argv[-1]).parents))
    except OpenCodeNotInstalled:
        npm = shutil.which("npm")
        if npm:
            try:
                cp = run([npm, "prefix", "-g"], timeout=15)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return f"cannot verify npm global prefix for {public}: {exc}"
            if cp.returncode != 0:
                return f"cannot verify npm global prefix for {public}: npm prefix -g exited {cp.returncode}: {(cp.stderr or cp.stdout).strip()[-240:]}"
            raw_prefix = cp.stdout.strip()
            if not raw_prefix or len(raw_prefix.splitlines()) != 1 or "\x00" in raw_prefix or not Path(raw_prefix).is_absolute():
                return f"cannot verify npm global prefix for {public}: npm prefix -g returned an invalid absolute path"
            try:
                prefix = Path(raw_prefix)
                if (prefix if os.name == "nt" else prefix / "bin").resolve() != public.parent.resolve():
                    return False
                if os.path.lexists(public):
                    from setup_opencode_npm_fresh import Layout
                    layout = Layout(prefix)
                    layout.validate()
                    if not any(os.path.lexists(p) for p in (layout.receipt, layout.intent)):
                        return f"не подтверждено владение npm shim вне PATH: {public}"
                return True
            except (OSError, ValueError) as exc:
                return f"cannot verify npm global prefix for {public}: {exc}"
    except (ValueError, OSError):
        pass
    return False


def _manifest_record(spec: ToolSpec, release: Path) -> dict[str, object]:
    venv = release / "venv"
    entries: dict[str, dict[str, str]] = {}
    for command in spec.entrypoints:
        if spec.runtime == "python-venv":
            target = _venv_command(venv, command)
        elif spec.runtime == "go-binary":
            target = _go_command(release, command)
        else:
            target = release / f"{command}.py"
        entries[command] = {
            "public_path": str(_public_entrypoint(spec, command)),
            "target": str(target),
        }
    result = {
        "owner": "agent-toolchain",
        "source": spec.source,
        "repo": spec.repo,
        "source_ref": spec.ref,
        "runtime": spec.runtime,
        "runtime_path": str(release),
        "entrypoints": entries,
        "health_contract": [list(check.argv) for check in spec.health_contract],
        "platforms": list(spec.platforms),
    }

    if spec.name == "proxy-tools" and spec.runtime == "python-builtin":
        result["core_identity"] = json.loads((release / BUNDLED_IDENTITY).read_text(encoding="utf-8"))
    if spec.runtime == "go-binary":
        result["binary_sha256"] = hashlib.sha256(_go_command(release, spec.entrypoints[0]).read_bytes()).hexdigest()
    return result


def _install_builtin(spec: ToolSpec, reporter: Reporter) -> Path | None:
    release = _release_dir(spec)
    if release.exists() or release.is_symlink():
        if _owned_release(release, spec):
            return release
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, f"runtime path exists but ownership is not proven: {release}")
        return None
    try:
        release.mkdir(parents=True)
        for relative, content in _builtin_payload(spec).items():
            target = release / relative
            atomic_write(target, content)
            if target.suffix == ".py" and target.name.endswith("-proxied.py") and os.name != "nt":
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        for command in spec.entrypoints:
            target = release / f"{command}.py"
            if os.name != "nt":
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        atomic_write(_marker_path(release), (json.dumps(_marker_payload(spec), sort_keys=True) + "\n").encode("utf-8"))
        reporter.add(f"{spec.name} runtime", STATE_CONFIGURED, f"installed bundled runtime: {release}")
        return release
    except OSError as exc:
        reporter.add(f"{spec.name} runtime", STATE_FAILED, f"cannot install builtin runtime: {exc}")
        return None


def reconcile_builtin_tool(spec: ToolSpec, reporter: Reporter, *, check: bool, manifest: dict[str, Any]) -> bool:
    if platform_name() not in spec.platforms:
        reporter.add(f"{spec.name} runtime", STATE_SKIPPED, f"not enabled on {platform_name()}")
        return False
    error = _validate_supported_spec(spec)
    if error:
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, error)
        return False
    release = _release_dir(spec)
    release_present = release.exists() or release.is_symlink()
    if release_present and not _owned_release(release, spec):
        reporter.add(
            f"{spec.name} runtime",
            STATE_CONFLICT,
            f"builtin runtime payload or ownership integrity check failed: {release}",
        )
        return False
    if not release_present:
        if check:
            reporter.add(f"{spec.name} runtime", STATE_MISSING, f"toolchainctl apply will install bundled runtime {release}")
            return False
        release = _install_builtin(spec, reporter)
        if release is None:
            return False
    else:
        reporter.add(f"{spec.name} runtime", STATE_OK, f"bundled runtime: {release}")
    for check_spec in spec.health_contract:
        target = release / f"{check_spec.argv[0]}.py"
        if not target.is_file():
            reporter.add(f"{spec.name} health", STATE_CONFLICT, f"builtin entrypoint is missing: {target}")
            return False
        cp = run([sys.executable, "-B", str(target), *check_spec.argv[1:]])
        if cp.returncode != 0:
            reporter.add(f"{spec.name} health", STATE_CONFLICT, f"health command failed: {cp.stderr.strip()[-240:]}")
            return False
    reporter.add(f"{spec.name} health", STATE_OK, "builtin runtime checks passed")
    desired = _manifest_record(spec, release)
    for command in spec.entrypoints:
        target = release / f"{command}.py"
        npm_slot = False
        if command == "opencode":
            public = _public_entrypoint(spec, command)
            npm_slot = _npm_owns_public_slot(public.with_suffix(".cmd") if os.name == "nt" else public)
            if isinstance(npm_slot, str):
                reporter.add("защита opencode", STATE_CONFLICT, npm_slot)
                del desired["entrypoints"][command]
                continue
            if npm_slot and (os.name != "nt" or not public.with_suffix(".cmd").is_file()):
                del desired["entrypoints"][command]
                _check_opencode_guard(spec, target, reporter, check, manifest)
                continue
        # A newly published public shim must not shadow an unsupported installation.
        guarded_first = (npm_slot or (command == "opencode" and not os.path.lexists(_public_entrypoint(spec, command))
                         and bool(shutil.which(command))))
        if guarded_first and not _check_opencode_guard(spec, target, reporter, check, manifest):
            del desired["entrypoints"][command]
            continue
        ok, _ = _reconcile_entrypoint(spec, command, target, manifest.get("managed_tools", {}).get(spec.name),
                                      reporter, check, npm=npm_slot)
        if not ok:
            if command != "opencode":
                return False
            reporter.add("защита opencode", STATE_CONFLICT if not check else STATE_OUTDATED,
                         f"защита не активна; проверьте {_public_entrypoint(spec, command)}")
            del desired["entrypoints"][command]
            continue
        if command == "opencode":
            if not guarded_first and not _check_opencode_guard(spec, target, reporter, check, manifest):
                continue
            if os.name == "nt" and not npm_slot:
                _prefer_windows_opencode(public, manifest, reporter, check)
        else:
            _report_resolution(spec, command, target, reporter)
    previous = manifest.setdefault("managed_tools", {}).get(spec.name)
    # Отказ проверки защиты не должен лишать следующий apply доказательства
    # владения ранее установленной неизменённой обёрткой.
    if os.name == "nt" and "opencode" in spec.entrypoints and "opencode" not in desired["entrypoints"]:
        old = _previous_entrypoint(previous, "opencode")
        public = _public_entrypoint(spec, "opencode")
        if old and old[0] in (public, public.with_suffix(".cmd")) and _current_entrypoint_is_owned(
                spec, "opencode", old[0], previous):
            desired["entrypoints"]["opencode"] = previous["entrypoints"]["opencode"]
    if previous != desired:
        if check:
            reporter.add(f"{spec.name} ownership metadata", STATE_OUTDATED, "managed_tools metadata will be recorded by apply")
            return False
        manifest["managed_tools"][spec.name] = desired
        reporter.add(f"{spec.name} ownership metadata", STATE_CONFIGURED, "recorded in ownership manifest")
        return True
    return False


def reconcile_python_tool(
    spec: ToolSpec,
    python_exe: str,
    reporter: Reporter,
    *,
    check: bool,
    skip_install: bool,
    manifest: dict[str, Any],
) -> bool:
    if platform_name() not in spec.platforms:
        reporter.add(f"{spec.name} runtime", STATE_SKIPPED, f"not enabled on {platform_name()}")
        return False
    unsupported = _validate_supported_spec(spec)
    if unsupported:
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, unsupported)
        return False
    if skip_install:
        reporter.add(f"{spec.name} runtime", STATE_SKIPPED, "managed tool runtime reconciliation skipped")
        return False

    release = _release_dir(spec)
    if (release.exists() or release.is_symlink()) and not _owned_release(release, spec):
        reporter.add(
            f"{spec.name} runtime",
            STATE_CONFLICT,
            f"runtime path exists but ownership is not proven: {release}",
        )
        return False
    if not release.exists():
        if check:
            prerequisite_ok, version = _venv_prerequisite(python_exe)
            if not prerequisite_ok:
                reporter.add(
                    f"{spec.name} runtime",
                    STATE_CONFLICT,
                    f"base Python {version} lacks venv/ensurepip. MANUAL ACTION REQUIRED: on Ubuntu/Debian run sudo apt-get update && sudo apt-get install -y python3-venv, or run toolchainctl apply --install-needed",
                )
            else:
                reporter.add(
                    f"{spec.name} runtime",
                    STATE_MISSING,
                    f"toolchainctl apply will install exact-ref isolated runtime {spec.ref[:12]} from {spec.repo}",
                )
            return False
        release = _install_release(spec, python_exe, reporter)
        if release is None:
            return False
    else:
        reporter.add(f"{spec.name} runtime", STATE_OK, f"exact ref {spec.ref[:12]}: {release}")

    ok, detail = _health(spec, release)
    if not ok:
        reporter.add(
            f"{spec.name} health",
            STATE_CONFLICT,
            "installed managed runtime failed health validation: " + detail,
        )
        return False
    reporter.add(f"{spec.name} health", STATE_OK, detail)

    managed_tools = manifest.setdefault("managed_tools", {})
    previous = managed_tools.get(spec.name)
    entrypoint_changed = False
    for command in spec.entrypoints:
        target = _venv_command(release / "venv", command)
        entrypoint_ok, changed = _reconcile_entrypoint(spec, command, target, previous, reporter, check)
        entrypoint_changed |= changed
        if not entrypoint_ok:
            return False
        _report_resolution(spec, command, target, reporter)

    desired = _manifest_record(spec, release)
    if previous != desired:
        if check:
            reporter.add(
                f"{spec.name} ownership metadata",
                STATE_OUTDATED,
                "managed_tools metadata does not match the exact-ref installed runtime; toolchainctl apply will record it",
            )
            return False
        managed_tools[spec.name] = desired
        reporter.add(f"{spec.name} ownership metadata", STATE_CONFIGURED, "recorded in ownership manifest")
        return True
    reporter.add(f"{spec.name} ownership metadata", STATE_OK, "ownership manifest matches installed runtime")
    return entrypoint_changed


def reconcile_go_tool(spec: ToolSpec, reporter: Reporter, *, check: bool, skip_install: bool, manifest: dict[str, Any]) -> bool:
    if platform_name() not in spec.platforms:
        reporter.add(f"{spec.name} runtime", STATE_SKIPPED, f"not enabled on {platform_name()}")
        return False
    unsupported = _validate_supported_spec(spec)
    if unsupported:
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, unsupported)
        return False
    if skip_install:
        reporter.add(f"{spec.name} runtime", STATE_SKIPPED, "managed tool runtime reconciliation skipped")
        return False
    release = _release_dir(spec)
    present = release.exists() or release.is_symlink()
    if present and not _owned_release(release, spec):
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, f"runtime ownership or binary integrity failed: {release}")
        return False
    if not present:
        if check:
            reporter.add(f"{spec.name} runtime", STATE_MISSING, f"toolchainctl apply will build exact-ref Go binary {spec.ref[:12]}")
            return False
        release = _install_go_release(spec, reporter)
        if release is None:
            return False
    else:
        reporter.add(f"{spec.name} runtime", STATE_OK, f"exact ref {spec.ref[:12]}: {release}")
    managed_tools = manifest.setdefault("managed_tools", {})
    previous = managed_tools.get(spec.name)
    if (isinstance(previous, dict) and previous.get("runtime_path") == str(release)
            and previous.get("source_ref") == spec.ref
            and previous.get("binary_sha256") != hashlib.sha256(_go_command(release, spec.entrypoints[0]).read_bytes()).hexdigest()):
        reporter.add(f"{spec.name} runtime", STATE_CONFLICT, "installed binary hash differs from ownership manifest; preserved")
        return False
    healthy, detail = _health_go(spec, release)
    if not healthy:
        reporter.add(f"{spec.name} health", STATE_CONFLICT, detail)
        return False
    reporter.add(f"{spec.name} health", STATE_OK, detail)
    entrypoint_changed = False
    for command in spec.entrypoints:
        target = _go_command(release, command)
        entrypoint_ok, changed = _reconcile_entrypoint(spec, command, target, previous, reporter, check)
        entrypoint_changed |= changed
        if not entrypoint_ok:
            return False
        _report_resolution(spec, command, target, reporter)
    desired = _manifest_record(spec, release)
    if previous != desired:
        if check:
            reporter.add(f"{spec.name} ownership metadata", STATE_OUTDATED, "managed_tools metadata will be recorded by apply")
            return False
        managed_tools[spec.name] = desired
        reporter.add(f"{spec.name} ownership metadata", STATE_CONFIGURED, "recorded in ownership manifest")
        return True
    reporter.add(f"{spec.name} ownership metadata", STATE_OK, "ownership manifest matches installed runtime")
    return entrypoint_changed


def reconcile_tool_specs(
    specs: dict[str, ToolSpec],
    python_exe: str,
    reporter: Reporter,
    *,
    check: bool,
    skip_install: bool,
    manifest: dict[str, Any],
) -> bool:
    changed = False
    for name in sorted(specs):
        spec = specs[name]
        if spec.runtime == "python-builtin":
            changed |= reconcile_builtin_tool(spec, reporter, check=check, manifest=manifest)
        elif spec.runtime == "go-binary":
            changed |= reconcile_go_tool(spec, reporter, check=check, skip_install=skip_install, manifest=manifest)
        else:
            changed |= reconcile_python_tool(spec, python_exe, reporter, check=check, skip_install=skip_install, manifest=manifest)
    return changed
