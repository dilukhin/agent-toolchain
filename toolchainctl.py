#!/usr/bin/env python3
"""Installed command for managing the agent-toolchain desired state."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath

import setup_core
import setup_workspace_trust
import setup_project_profile
import setup_opencode_permissions_pilot_metrics as p0_metrics
import setup_opencode_permissions_pilot_control as p0_control
import setup_opencode_permissions_pilot_enable as p0_enable
from toolchain_state import state_base as _state_base, default_state_dir
from core_identity import CORE_SEMVER, read_identity, version_text
from setup_lib import (
    Reporter,
    STATE_CONFIGURED,
    STATE_CONFLICT,
    STATE_FAILED,
    STATE_INFO,
    STATE_OUTDATED,
    atomic_write,
    backup_file,
    parse_jsonc_object,
    resolve_credential_path,
    routerai_file_credential,
    sha256_bytes,
)
from setup_managed_tools import reconcile_tool_specs
from setup_manifest import load_manifest, save_manifest
from setup_migration import (
    OPENCODE_SEMANTIC_MODES,
    inspect_model_choices,
    adopt_legacy_opencode_config,
    inspect_managed_opencode_paths,
    preview_opencode_config_target,
)
from setup_path import reconcile_public_bin_path
from setup_tool_skills import reconcile_pinned_tool_skills
from setup_tools import BranchUnavailable, resolve_tool_sources
from setup_external_updates import cache_path, last_success_note, load_cache, refresh
from setup_inventory import common_external_cli_inventory
import setup_yc_transitional_guard
import setup_yc_owner_component
import setup_agent_inventory
import setup_agent_roles
import setup_models
import setup_profiles
import setup_model_catalog

PRODUCT = "agent-toolchain"
LEGACY_PRODUCT = "opencode_setup"
CORE_MARKER = ".agent-toolchain-managed-core.json"
UPDATE_REPOSITORY = "dilukhin/agent-toolchain"
UPDATE_BRANCH = "main"
_GITHUB_API_BRANCH = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/branches/{UPDATE_BRANCH}"
_GITHUB_ARCHIVE_PREFIX = f"https://codeload.github.com/{UPDATE_REPOSITORY}/zip/"
_UPDATE_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_UPDATE_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
_UPDATE_MAX_MEMBERS = 10000
_PRE_BUNDLE_CORE_FILES = (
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
    "setup_opencode_permissions_pilot_metrics.py",
    "setup_opencode_permissions_pilot.py",
    "setup_opencode_permissions_pilot_impl.py",
    "setup_opencode_permissions_pilot_source.py",
    "setup_opencode_permissions_pilot_control.py",
    "setup_opencode_permissions_pilot_enable.py",
    "workspace_trust_contract.py",
    "config_data.json",
)
_CORE_REQUIRED_FILES = _PRE_BUNDLE_CORE_FILES + ("setup_builtin_skills.py",)
_CORE_REQUIRED_TREES = ("templates", "skills/remote-long-running", "native")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class StateMigrationError(RuntimeError):
    pass


class SelfUpdateError(RuntimeError):
    pass


def _version_text() -> str:
    """Return identity for the running core without consulting a checkout or remote state."""
    return version_text("toolchainctl", read_identity(Path(__file__).resolve().parent))


def legacy_state_dir() -> Path:
    override = os.environ.get("OPENCODE_SETUP_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    base = _state_base()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return base / LEGACY_PRODUCT / "state"
    return base / LEGACY_PRODUCT


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _validate_owned_state(path: Path, label: str) -> None:
    if path.is_symlink():
        raise StateMigrationError(f"{label} state path is a symlink; refusing to adopt ambiguous ownership: {path}")
    if not path.is_dir():
        raise StateMigrationError(f"{label} state path exists but is not a directory: {path}")
    manifest_path = path / "manifest.json"
    if not manifest_path.is_file():
        raise StateMigrationError(
            f"{label} state exists but has no ownership manifest: {manifest_path}; refusing to adopt unknown state"
        )
    _manifest, error, _pending = load_manifest(manifest_path)
    if error:
        raise StateMigrationError(f"{label} ownership manifest is not valid: {error}")


def _validate_legacy_state(path: Path) -> None:
    _validate_owned_state(path, "legacy")


def _validate_copied_state(path: Path) -> None:
    _validate_owned_state(path, "copied")


def prepare_state(*, check: bool) -> tuple[Path, str | None, str | None]:
    """Select current state and perform the one-way legacy import only on apply."""
    new = default_state_dir()
    legacy = legacy_state_dir()
    new_present = _path_present(new)
    legacy_present = _path_present(legacy)

    if new_present:
        _validate_owned_state(new, "agent-toolchain")
        if legacy_present:
            return new, "info", f"legacy state retained as inactive backup: {legacy}"
        return new, None, None
    if not legacy_present:
        return new, None, None

    _validate_legacy_state(legacy)
    if check:
        return legacy, "outdated", f"legacy state detected; toolchainctl apply will import it once into {new}"

    new.parent.mkdir(parents=True, exist_ok=True)
    temporary = new.parent / f".{new.name}.migration-{os.getpid()}-{uuid.uuid4().hex}"
    if _path_present(temporary):
        raise StateMigrationError(f"temporary migration path already exists: {temporary}")
    try:
        shutil.copytree(legacy, temporary, symlinks=True)
        _validate_copied_state(temporary)
        if _path_present(new):
            raise StateMigrationError(f"new state path appeared concurrently; refusing to replace it: {new}")
        os.replace(temporary, new)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    return new, "configured", f"legacy state imported to {new}; original retained unchanged at {legacy}"


def _skills_path() -> Path:
    return Path(os.environ.get("OPENCODE_SKILLS_DIR", str(Path.home() / ".agents" / "skills"))).expanduser().absolute()


def _default_paths() -> dict[str, Path]:
    home = Path.home()
    config_dir = Path(os.environ.get("OPENCODE_CONFIG_DIR", str(home / ".config" / "opencode"))).expanduser().resolve()
    credential_dir = Path(os.environ.get("OPENCODE_CREDENTIAL_DIR", str(config_dir / "credentials"))).expanduser().resolve()
    stash_dir = Path(os.environ.get("OPENCODE_STASH_DIR", str(home / "projects" / "stash" / "opencode.ai"))).expanduser().resolve()
    skills_dir = _skills_path().resolve()
    projects_dir = Path(os.environ.get("OPENCODE_PROJECTS_DIR", str(home / "projects"))).expanduser().resolve()
    return {
        "config": config_dir,
        "credential": credential_dir,
        "stash": stash_dir,
        "skills": skills_dir,
        "projects": projects_dir,
    }



_LINUX_APT_BASE_PACKAGES = (
    ("ca-certificates", None),
    ("curl", "curl"),
    ("wget", "wget"),
    ("git", "git"),
    ("openssh-client", "ssh"),
    ("tar", "tar"),
    ("gzip", "gzip"),
    ("unzip", "unzip"),
)
_OPENCODE_V2_INSTALL_URL = "https://opencode.ai/v2/install"


def _read_os_release() -> dict[str, str]:
    path = Path("/etc/os-release")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for line in lines:
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key] = value.strip().strip('"')
    return result


def _debian_family_linux() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    data = _read_os_release()
    distro = data.get("ID", "").lower()
    likes = set(data.get("ID_LIKE", "").lower().split())
    return distro in {"ubuntu", "debian", "linuxmint"} or bool({"debian", "ubuntu"} & likes)


def _dpkg_package_installed(package: str) -> bool:
    dpkg = shutil.which("dpkg-query")
    if not dpkg:
        return False
    cp = subprocess.run(
        [dpkg, "-W", "-f=${Status}", package],
        capture_output=True,
        text=True,
        check=False,
    )
    return cp.returncode == 0 and "install ok installed" in cp.stdout


def _python_venv_available(python_exe: str = sys.executable) -> bool:
    cp = subprocess.run(
        [python_exe, "-B", "-c", "import ensurepip, venv"],
        capture_output=True,
        text=True,
        check=False,
    )
    return cp.returncode == 0


def _go_122_available() -> tuple[bool, str]:
    go = shutil.which("go")
    if not go:
        return False, "Go not found"
    cp = subprocess.run([go, "version"], capture_output=True, text=True, check=False)
    text = (cp.stdout or cp.stderr).strip()
    if cp.returncode != 0:
        return False, text or "go version failed"
    match = re.search(r"\bgo(\d+)\.(\d+)", text)
    if not match:
        return False, text or "unrecognized Go version"
    version = (int(match.group(1)), int(match.group(2)))
    return version >= (1, 22), text


def _prepend_process_path(path: Path) -> None:
    if not path.is_dir():
        return
    value = str(path)
    current = os.environ.get("PATH", "")
    entries = current.split(os.pathsep) if current else []
    if value not in entries:
        os.environ["PATH"] = value + (os.pathsep + current if current else "")


def _running_via_sudo_as_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return bool(
        callable(geteuid)
        and geteuid() == 0
        and os.environ.get("SUDO_USER")
    )


def _prepare_apt_command() -> tuple[list[str] | None, str | None]:
    """Return an apt command prefix after explicit interactive sudo authorization."""
    apt = shutil.which("apt-get")
    if not apt:
        return None, "apt-get is required for --install-needed"

    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid) and geteuid() == 0:
        return [apt], None

    sudo = shutil.which("sudo")
    if not sudo:
        return None, "sudo is required to install system packages as a regular user"

    print("install-needed: requesting sudo authorization for system package installation")
    authorized = subprocess.run([sudo, "-v"], check=False)
    if authorized.returncode != 0:
        return None, "sudo authorization failed; no system packages were changed"

    return [sudo, "-n", apt], None


def _run_apt(base: list[str], args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*base, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _install_opencode_v2() -> tuple[bool, str]:
    if shutil.which("opencode"):
        return True, "OpenCode already available"
    curl = shutil.which("curl")
    bash = shutil.which("bash")
    if not curl or not bash:
        return False, "curl and bash are required for the official OpenCode v2 installer"
    downloaded = subprocess.run(
        [curl, "-fsSL", _OPENCODE_V2_INSTALL_URL],
        capture_output=True,
        text=True,
        check=False,
    )
    if downloaded.returncode != 0:
        return False, "OpenCode installer download failed: " + (downloaded.stderr or "").strip()[-300:]
    installed = subprocess.run(
        [bash],
        input=downloaded.stdout,
        capture_output=True,
        text=True,
        check=False,
    )
    if installed.returncode != 0:
        return False, "OpenCode installer failed: " + (installed.stderr or installed.stdout).strip()[-300:]
    for candidate in (Path.home() / ".opencode" / "bin", Path.home() / ".local" / "bin"):
        _prepend_process_path(candidate)
    opencode = shutil.which("opencode")
    if not opencode:
        return False, "OpenCode installer completed but the opencode command is not resolvable in this process"
    return True, f"OpenCode available: {opencode}"


def _install_needed_prerequisites() -> int:
    """Install an allowlisted Ubuntu/Debian prerequisite set after explicit user opt-in."""
    if _running_via_sudo_as_root():
        print(
            "install-needed: do not run the whole toolchain with sudo. "
            "Run 'toolchainctl apply --install-needed' as the regular user; "
            "it will request sudo only for system package installation.",
            file=sys.stderr,
        )
        return 2
    if not _debian_family_linux():
        print(
            "--install-needed currently supports only Debian/Ubuntu-family Linux; no system packages were changed",
            file=sys.stderr,
        )
        return 2

    packages: list[str] = []
    for package, command in _LINUX_APT_BASE_PACKAGES:
        if _dpkg_package_installed(package):
            continue
        if command is None or shutil.which(command) is None:
            packages.append(package)

    venv_was_missing = not _python_venv_available()
    if venv_was_missing and not _dpkg_package_installed("python3-venv"):
        packages.append("python3-venv")

    go_ok, _go_detail = _go_122_available()
    if not go_ok and not _dpkg_package_installed("golang-go"):
        packages.append("golang-go")

    apt_base: list[str] | None = None
    needs_system_packages = bool(packages) or venv_was_missing
    if needs_system_packages:
        apt_base, apt_error = _prepare_apt_command()
        if apt_base is None:
            print(f"install-needed: {apt_error}", file=sys.stderr)
            return 2
        updated = _run_apt(apt_base, ["update"])
        if updated.returncode != 0:
            detail = (updated.stderr or updated.stdout).strip()[-400:]
            print(f"install-needed: apt-get update failed: {detail}", file=sys.stderr)
            return 2

    if packages:
        print("install-needed: apt packages: " + " ".join(packages))
        assert apt_base is not None
        installed = _run_apt(apt_base, ["install", "-y", *packages])
        if installed.returncode != 0:
            detail = (installed.stderr or installed.stdout).strip()[-400:]
            print(f"install-needed: apt-get install failed: {detail}", file=sys.stderr)
            return 2

    if not _python_venv_available():
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        versioned = f"python{version}-venv"
        if not _dpkg_package_installed(versioned):
            print(f"install-needed: python3-venv did not provide ensurepip for Python {version}; trying {versioned}")
            assert apt_base is not None
            installed = _run_apt(apt_base, ["install", "-y", versioned])
            if installed.returncode != 0:
                detail = (installed.stderr or installed.stdout).strip()[-400:]
                print(
                    f"install-needed: cannot install venv/ensurepip support for Python {version}. "
                    f"Try: sudo apt-get install -y {versioned}. {detail}",
                    file=sys.stderr,
                )
                return 2
        if not _python_venv_available():
            print(
                f"install-needed: Python {version} still cannot import ensurepip/venv after package installation",
                file=sys.stderr,
            )
            return 2

    go_ok, go_detail = _go_122_available()
    if not go_ok:
        print(
            "install-needed: distro Go is still below the required Go 1.22+ level "
            f"({go_detail}). Install a current Go release, then rerun toolchainctl apply --install-needed.",
            file=sys.stderr,
        )
        return 2

    opencode_ok, opencode_detail = _install_opencode_v2()
    if not opencode_ok:
        print(f"install-needed: {opencode_detail}", file=sys.stderr)
        return 2

    print("install-needed: Python venv/ensurepip available")
    print(f"install-needed: {go_detail}")
    print(f"install-needed: {opencode_detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="toolchainctl", description="Manage the installed agent toolchain safely.")
    parser.add_argument("--version", action="version", version=_version_text(), help="show running core version and exit")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "apply"):
        cmd = sub.add_parser(name, help="read-only state check" if name == "check" else "apply desired state")
        cmd.add_argument("--force", action="store_true", help="replace only already-owned modified content with backup")
        cmd.add_argument("--skip-package-install", action="store_true", help=argparse.SUPPRESS)
        cmd.add_argument("--skip-dependency-install", action="store_true", help=argparse.SUPPRESS)
        cmd.add_argument("--ssh-relay-url", help=argparse.SUPPRESS)
        cmd.add_argument("--agent-safe-url", help=argparse.SUPPRESS)
        if name == "apply":
            cmd.add_argument(
                "--install-needed",
                action="store_true",
                help="install missing allowlisted Debian/Ubuntu prerequisites before apply",
            )
    setup_profiles.add_parser(sub)
    updates = sub.add_parser("updates", help="read-only external CLI update advisories")
    update_sub = updates.add_subparsers(dest="updates_command", required=True)
    update_sub.add_parser("refresh", help="query providers and atomically refresh advisory cache")
    update_sub.add_parser("show", help="show cached advisories without network access")
    update = sub.add_parser("update", help="update the installed agent-toolchain core from GitHub main")
    update.add_argument("--apply", action="store_true", help="run the freshly installed toolchainctl apply after update")
    diff_cmd = sub.add_parser("diff", help="show a read-only diagnostic diff for a managed component")
    diff_cmd.add_argument("component", choices=("opencode-config",), help="managed component to inspect")
    adopt_cmd = sub.add_parser("adopt", help="explicitly adopt a reviewed legacy-drift payload into semantic ownership")
    adopt_cmd.add_argument("component", choices=("opencode-config", "opencode-backend"), help="managed component to adopt")
    adopt_cmd.add_argument("--expected-sha", required=True, help="exact sha256 of the reviewed current payload")
    setup_yc_transitional_guard.add_cli_parser(sub)
    setup_yc_owner_component.add_cli_parser(sub)
    setup_agent_inventory.add_cli_parser(sub)
    setup_models.add_cli_parser(sub)
    setup_workspace_trust.add_cli_parser(sub)
    setup_project_profile.add_parser(sub)
    p0 = sub.add_parser("p0", help="explicit OpenCode Permissions P0 pilot controls")
    p0_sub = p0.add_subparsers(dest="p0_command", required=True)
    enabled = p0_sub.add_parser("enable", help="opt in to P0 for one Git workspace")
    enabled.add_argument("--workspace", type=Path, required=True, help="absolute Git workspace root")
    status = p0_sub.add_parser("status", help="read P0 ownership and effective local state")
    status.add_argument("--workspace", type=Path, help="project-scoped pilot root")
    disabled = p0_sub.add_parser("disable", help="remove only an owned P0 pilot")
    disabled.add_argument("--workspace", type=Path, help="project-scoped pilot root")
    metrics = p0_sub.add_parser("metrics", help="read current privacy-bounded P0 snapshots")
    metrics.add_argument("--artifact-id", help="exact historical pilot artifact ID after disable")
    return parser


def _updates_phase(args: argparse.Namespace) -> int:
    if args.updates_command == "refresh":
        setup_model_catalog.refresh_models(setup_models.recommendations())
        try:
            data = refresh()
        except Exception:
            print("Не удалось обновить сведения о версиях программ. Проверьте доступ к кэшу и менеджеру пакетов.", file=sys.stderr)
            return 0
    else:
        data = load_cache()
    print(f"cache: {cache_path()}")
    tools = data.get("tools", {})
    names = ("opencode", "codex")
    inventories = common_external_cli_inventory() if any(not tools.get(name) for name in names) else {}
    for name in names:
        record = tools.get(name, {})
        active = inventories[name].active if not record else None
        provider = record.get("provider") or (active.provider if active else "unknown")
        installed = record.get("installed_version") or (active.version if active else None) or "unknown"
        print(f"{name}: provider={provider} installed={installed} "
              f"latest={record.get('latest_version') or 'unknown'} status={record.get('status', 'missing')}")
        detail = record.get("reason") or record.get("error")
        if detail:
            print(f"  {detail}")
        history = last_success_note(record)
        if history:
            print(f"  {history}")
    return 0



_SENSITIVE_CONFIG_KEY_RE = re.compile(
    r"(?:api[_-]?key|token|secret|password|credential|authorization)",
    re.IGNORECASE,
)


def _redact_sensitive_config(value: object) -> object:
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            redacted[key] = "<redacted>" if _SENSITIVE_CONFIG_KEY_RE.search(str(key)) else _redact_sensitive_config(item)
        return redacted
    if isinstance(value, list):
        return [_redact_sensitive_config(item) for item in value]
    return value


def _changed_json_paths(before: object, after: object, path: str = "$") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        changes: list[str] = []
        for key in sorted(set(before) | set(after)):
            child = f"{path}.{key}"
            if key not in before or key not in after:
                changes.append(child)
            else:
                changes.extend(_changed_json_paths(before[key], after[key], child))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        return [] if before == after else [path]
    return [] if before == after else [path]


def _opencode_diff_target(
    existing: dict[str, object],
    manifest: dict[str, object],
    config_dir: Path,
    destination: Path,
) -> tuple[dict[str, object] | None, str | None]:
    credential_ref = routerai_file_credential(existing)
    credential_path: Path | None = None
    if credential_ref:
        credential_path = resolve_credential_path(credential_ref, config_dir)
    else:
        credentials = manifest.get("credentials")
        if isinstance(credentials, dict):
            routerai = credentials.get("routerai")
            if isinstance(routerai, dict):
                path = routerai.get("path")
                if isinstance(path, str) and path:
                    credential_path = resolve_credential_path(path, config_dir)
    if credential_path is None:
        return None, "не удалось определить путь RouterAI credential; безопасный target diff построить нельзя"

    desired_data = setup_core.render_config(
        Path(__file__).resolve().parent / "templates" / "opencode.jsonc",
        credential_path,
    )
    record = manifest.get("managed_files", {}).get("OpenCode config")
    previous = record if isinstance(record, dict) else None
    target, target_error = preview_opencode_config_target(
        destination=destination,
        desired_data=desired_data,
        previous=previous,
    )
    if target_error or target is None:
        return None, f"не удалось построить фактический managed target: {target_error or 'unknown target error'}"
    return target, None


def _run_diff(args: argparse.Namespace) -> int:
    if args.component != "opencode-config":
        print(f"unsupported diff component: {args.component}", file=sys.stderr)
        return 2
    try:
        state_dir, _migration_state, _migration_detail = prepare_state(check=True)
    except StateMigrationError as exc:
        print(f"не удалось определить state для diff: {exc}", file=sys.stderr)
        return 2

    manifest, manifest_error, _pending = load_manifest(state_dir / "manifest.json")
    if manifest_error:
        print(f"не удалось прочитать ownership manifest: {manifest_error}", file=sys.stderr)
        return 2

    config_dir = _default_paths()["config"]
    record = manifest.get("managed_files", {}).get("OpenCode config")
    recorded_path = record.get("path") if isinstance(record, dict) else None
    destination = (
        Path(recorded_path).expanduser().resolve()
        if isinstance(recorded_path, str)
        else (config_dir / "opencode.jsonc")
    )
    if not destination.is_file():
        print(f"OpenCode config не является обычным файлом: {destination}", file=sys.stderr)
        return 2

    current_data = destination.read_bytes()
    current_hash = sha256_bytes(current_data)
    recorded_hash = record.get("sha256") if isinstance(record, dict) else None
    record_mode = record.get("mode") if isinstance(record, dict) else None
    legacy_whole_file = (
        isinstance(record, dict)
        and record_mode in (None, "merged-json", "merged-json-sibling-provider")
    )
    existing, parse_error, _features = parse_jsonc_object(current_data)
    if parse_error or existing is None:
        print(f"OpenCode config: {destination}", file=sys.stderr)
        print(f"не удалось разобрать текущий JSONC: {parse_error or 'unknown parse error'}", file=sys.stderr)
        return 2

    target, target_error = _opencode_diff_target(existing, manifest, config_dir, destination)
    print(f"OpenCode config: {destination}")
    print(f"recorded sha256: {recorded_hash or 'нет записи'}")
    print(f"current  sha256: {current_hash}")
    managed_drift: list[str] = []
    drift_error: str | None = None
    if isinstance(record, dict) and record_mode in OPENCODE_SEMANTIC_MODES:
        local, managed_drift, drift_error = inspect_model_choices(existing, record)
        if local:
            print("Личные настройки моделей сохраняются. " + ", ".join(sorted(local)))
        managed_paths = record.get("managed_paths")
        managed_count = len(managed_paths) if isinstance(managed_paths, dict) else 0
        print(f"ownership: semantic managed paths: {managed_count}")
        if drift_error:
            print(f"ownership: semantic evidence invalid: {drift_error}")
        elif managed_drift:
            print("ownership: изменены принадлежащие agent-toolchain JSON-пути:")
            for path in managed_drift:
                print(f"  - {path}")
        elif local and set(local).intersection(managed_paths):
            print("Обычный toolchainctl apply сохранит личные настройки в учёте полей.")
        elif recorded_hash and recorded_hash != current_hash:
            print("ownership: whole-file hash differs, but managed semantic paths are intact; user fields outside ownership are allowed")
        else:
            print("ownership: managed semantic paths are intact")
    elif isinstance(record, dict) and not legacy_whole_file:
        print(f"ownership: unsupported OpenCode ownership mode: {record_mode!r}")
        return 2
    elif recorded_hash and recorded_hash != current_hash:
        print("ownership: legacy whole-file hash differs; automatic path-level migration is blocked")
        print("исторический diff недоступен: agent-toolchain хранит hash, а не копию config, чтобы не дублировать возможные секреты")
    elif recorded_hash:
        print("ownership: legacy whole-file hash совпадает; обычный apply может мигрировать ownership в semantic paths")
    else:
        print("ownership: для OpenCode config нет записанного managed ownership")

    if drift_error:
        return 2
    if target_error or target is None:
        print(f"managed target: {target_error}", file=sys.stderr)
        return 2

    changed_paths = _changed_json_paths(existing, target)
    redacted_current = _redact_sensitive_config(existing)
    redacted_target = _redact_sensitive_config(target)
    if not changed_paths:
        print("managed target: управляемые поля уже совпадают; semantic diff отсутствует")
        if legacy_whole_file and recorded_hash and recorded_hash != current_hash:
            print("вывод: legacy ownership drift блокирует автоматическую миграцию; --force не усыновляет неизвестные изменения")
            print(f"явное принятие проверенного текущего payload: toolchainctl adopt opencode-config --expected-sha {current_hash}")
        elif record_mode in OPENCODE_SEMANTIC_MODES and managed_drift:
            print("вывод: изменены уже принадлежащие semantic paths; требуется review перед явным repair")
        return 0

    print("managed target: изменятся JSON-пути:")
    for path in changed_paths:
        print(f"  - {path}")
    print("sensitive values: redacted")
    before = json.dumps(redacted_current, ensure_ascii=False, indent=2).splitlines(keepends=True)
    after = json.dumps(redacted_target, ensure_ascii=False, indent=2).splitlines(keepends=True)
    sys.stdout.writelines(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"{destination} (current, redacted)",
            tofile="agent-toolchain managed target (redacted)",
        )
    )
    if legacy_whole_file and recorded_hash and recorded_hash != current_hash:
        print("после проверки: --force не усыновляет legacy drift")
        print(f"если текущий config проверен и должен стать базой semantic ownership: toolchainctl adopt opencode-config --expected-sha {current_hash}")
    elif record_mode in OPENCODE_SEMANTIC_MODES and managed_drift:
        print("после проверки: toolchainctl apply --force восстановит только уже доказанно принадлежащие semantic paths")
    else:
        print("после проверки: toolchainctl apply выполнит безопасный semantic merge управляемых полей")
    return 0


def _run_adopt(args: argparse.Namespace) -> int:
    if args.component == "opencode-backend":
        from setup_inventory import raw_opencode_target
        from opencode_legacy import reconcile_installation
        from opencode_winlock import explain_guard_file_error
        if not re.fullmatch(r"[0-9a-f]{64}", args.expected_sha or ""):
            print("--expected-sha: нужен SHA-256 проверенного файла", file=sys.stderr)
            return 2
        try:
            _, argv = raw_opencode_target()
            vendor = Path(argv[-1])
            try:
                reconcile_installation(vendor, check=False, expected_sha=args.expected_sha)
            except OSError as exc:
                raise ValueError(explain_guard_file_error(vendor, exc)) from exc
        except (ValueError, OSError) as exc:
            print(f"modified/conflict  OpenCode backend  {exc}", file=sys.stderr)
            return 2
        print(f"configured  OpenCode backend  guard восстановлен: {vendor}")
        return 0
    if args.component != "opencode-config":
        print(f"unsupported adopt component: {args.component}", file=sys.stderr)
        return 2
    if re.fullmatch(r"[0-9a-f]{64}", args.expected_sha or "") is None:
        print("--expected-sha must be exactly 64 lowercase hex characters", file=sys.stderr)
        return 2
    try:
        state_dir, migration_state, migration_detail = prepare_state(check=False)
    except StateMigrationError as exc:
        print(f"modified/conflict  agent-toolchain state migration  {exc}", file=sys.stderr)
        return 2
    if migration_detail and migration_state:
        print(f"{migration_state:<18}agent-toolchain state migration  {migration_detail}")

    manifest_path = state_dir / "manifest.json"
    manifest, manifest_error, migration_pending = load_manifest(manifest_path)
    if manifest_error:
        print(f"modified/conflict  ownership manifest  {manifest_error}", file=sys.stderr)
        return 2

    config_dir = _default_paths()["config"]
    record = manifest.get("managed_files", {}).get("OpenCode config")
    recorded_path = record.get("path") if isinstance(record, dict) else None
    destination = (
        Path(recorded_path).expanduser().resolve()
        if isinstance(recorded_path, str)
        else (config_dir / "opencode.jsonc")
    )
    if not destination.is_file():
        print(f"modified/conflict  OpenCode config  destination is not a regular file: {destination}", file=sys.stderr)
        return 2

    current_data = destination.read_bytes()
    existing, parse_error, _features = parse_jsonc_object(current_data)
    if parse_error or existing is None:
        print(f"modified/conflict  OpenCode config  {parse_error or 'current config cannot be parsed'}", file=sys.stderr)
        return 2

    credential_ref = routerai_file_credential(existing)
    credential_path: Path | None = None
    if credential_ref:
        credential_path = resolve_credential_path(credential_ref, config_dir)
    else:
        credentials = manifest.get("credentials")
        if isinstance(credentials, dict):
            routerai = credentials.get("routerai")
            if isinstance(routerai, dict):
                path = routerai.get("path")
                if isinstance(path, str) and path:
                    credential_path = resolve_credential_path(path, config_dir)
    if credential_path is None:
        print("modified/conflict  OpenCode config  cannot resolve RouterAI credential path for safe adoption", file=sys.stderr)
        return 2

    desired_data = setup_core.render_config(
        Path(__file__).resolve().parent / "templates" / "opencode.jsonc",
        credential_path,
    )
    reporter = Reporter()
    changed = adopt_legacy_opencode_config(
        destination=destination,
        desired_data=desired_data,
        source_label="opencode_setup:managed-merge:templates/opencode.jsonc",
        manifest=manifest,
        reporter=reporter,
        expected_current_sha=args.expected_sha,
        state_dir=state_dir,
    )
    if changed or migration_pending:
        try:
            save_manifest(manifest_path, manifest)
        except (OSError, ValueError) as exc:
            reporter.add("ownership manifest", STATE_FAILED, f"cannot save {manifest_path}: {exc}")
        else:
            reporter.add("ownership manifest", STATE_CONFIGURED, f"semantic ownership recorded: {manifest_path}")
    reporter.render()
    return 2 if reporter.has_conflict else 0

def _run_agent_adopt_model(args: argparse.Namespace) -> int:
    if args.role not in setup_agent_roles.ADOPTABLE_MODEL_ROLES:
        print(
            "unsupported role for model-only adoption: " + str(args.role),
            file=sys.stderr,
        )
        return 2
    if re.fullmatch(r"[0-9a-f]{64}", args.expected_sha or "") is None:
        print("--expected-sha must be exactly 64 lowercase hex characters", file=sys.stderr)
        return 2
    try:
        state_dir, migration_state, migration_detail = prepare_state(check=False)
    except StateMigrationError as exc:
        print(f"modified/conflict  agent-toolchain state migration  {exc}", file=sys.stderr)
        return 2
    if migration_detail and migration_state:
        print(f"{migration_state:<18}agent-toolchain state migration  {migration_detail}")

    manifest_path = state_dir / "manifest.json"
    manifest, manifest_error, migration_pending = load_manifest(manifest_path)
    if manifest_error:
        print(f"modified/conflict  ownership manifest  {manifest_error}", file=sys.stderr)
        return 2

    config = json.loads((Path(__file__).resolve().parent / "config_data.json").read_text(encoding="utf-8"))
    desired_models = setup_agent_roles.desired_role_models(config)
    desired_model = desired_models.get(args.role)
    if desired_model is None:
        print(f"modified/conflict  OpenCode agent model {args.role}  current policy has no target model", file=sys.stderr)
        return 2

    config_dir = _default_paths()["config"]
    destination = config_dir / "agents" / f"{args.role}.md"
    reporter = Reporter()
    changed = setup_agent_roles.adopt_agent_model(
        role=args.role,
        destination=destination,
        desired_model=desired_model,
        expected_current_sha=args.expected_sha,
        manifest=manifest,
        reporter=reporter,
        state_dir=state_dir,
    )
    if changed or migration_pending:
        try:
            save_manifest(manifest_path, manifest)
        except (OSError, ValueError) as exc:
            reporter.add("ownership manifest", STATE_FAILED, f"cannot save {manifest_path}: {exc}")
        else:
            reporter.add("ownership manifest", STATE_CONFIGURED, f"agent model ownership recorded: {manifest_path}")
    reporter.render()
    return 2 if reporter.has_conflict else 0


def _core_argv(args: argparse.Namespace, state_dir: Path) -> list[str]:
    paths = _default_paths()
    argv = [
        "--repo-root", str(Path(__file__).resolve().parent),
        "--config-dir", str(paths["config"]),
        "--stash-dir", str(paths["stash"]),
        "--credential-dir", str(paths["credential"]),
        "--skills-dir", str(_skills_path()),
        "--state-dir", str(state_dir),
        "--projects-dir", str(paths["projects"]),
        "--python", sys.executable,
        "--skip-dependency-install",
    ]
    if args.command == "check":
        argv.append("--check")
    if args.force:
        argv.append("--force")
    if args.skip_package_install:
        argv.append("--skip-package-install")
    if args.ssh_relay_url:
        argv.extend(["--ssh-relay-url", args.ssh_relay_url])
    if args.agent_safe_url:
        argv.extend(["--agent-safe-url", args.agent_safe_url])
    return argv


def _managed_phase(state_dir: Path, *, plan: setup_profiles.InstallationPlan,
                   check: bool, skip_install: bool, force: bool) -> int:
    reporter = Reporter()
    env_cfg = plan.config["managed_environment"]
    declared = plan.specs
    specs, failures = resolve_tool_sources(declared, check=check)
    for name, failure in failures.items():
        branch = declared[name].tracking_branch
        unavailable = isinstance(failure, BranchUnavailable)
        consequence = ("Инструмент и связанные навыки не проверены." if check else
                       "Установка управляемых инструментов остановлена.")
        command = "check" if check else "apply"
        retry = f" Повторите `toolchainctl {command}`." if unavailable else ""
        reporter.add(f"Источник {name}", STATE_FAILED if unavailable else STATE_CONFLICT,
                     f"Ветка {branch}. {failure} {consequence}{retry}")
    if failures and not check:
        reporter.render()
        return 2

    manifest_path = state_dir / "manifest.json"
    manifest, error, migration_pending = load_manifest(manifest_path)
    if error:
        reporter.add("ownership manifest", STATE_CONFLICT, error)
        reporter.render()
        return 2
    changed = migration_pending
    if migration_pending:
        reporter.add(
            "ownership manifest schema",
            STATE_OUTDATED if check else STATE_CONFIGURED,
            "legacy schema is valid; apply persists schema 2 before recording managed tools",
        )

    changed |= reconcile_public_bin_path(manifest, reporter, check=check)
    changed |= reconcile_tool_specs(
        specs,
        sys.executable,
        reporter,
        check=check,
        skip_install=skip_install,
        manifest=manifest,
    )
    paths = _default_paths()
    changed |= reconcile_pinned_tool_skills(
        env_cfg,
        specs,
        manifest,
        reporter,
        skills_dir=paths["skills"],
        state_dir=state_dir,
        check=check,
        force=force,
        skip_install=skip_install,
    )
    if not check and changed:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            save_manifest(manifest_path, manifest)
        except (OSError, ValueError) as exc:
            reporter.add("ownership manifest", STATE_FAILED, f"cannot save {manifest_path}: {exc}")
        else:
            reporter.add("ownership manifest", STATE_CONFIGURED, f"managed tool ownership recorded: {manifest_path}")

    reporter.render()
    return 2 if reporter.has_conflict else 0


def _managed_model_aliases(repo_root: Path, config: dict) -> dict[str, set[str]]:
    policy_path = repo_root / "templates" / "routerai_model_policy.json"
    catalog_path = repo_root / "templates" / "routerai_catalog.generated.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    policy_models = policy.get("models")
    managed_names = catalog.get("managed_names", {})
    if not isinstance(policy_models, dict) or not isinstance(managed_names, dict):
        raise ValueError("RouterAI policy/catalog schema is invalid")
    aliases: dict[str, set[str]] = {}
    config_models = config.get("models", {})
    for model_id, spec in policy_models.items():
        if not isinstance(spec, dict):
            raise ValueError(f"RouterAI policy model is not an object: {model_id}")
        names: set[str] = set()
        legacy = spec.get("legacy_names", [])
        if isinstance(legacy, list):
            names.update(x for x in legacy if isinstance(x, str) and x)
        generated = managed_names.get(model_id, [])
        if isinstance(generated, list):
            names.update(x for x in generated if isinstance(x, str) and x)
        current = config_models.get(model_id) if isinstance(config_models, dict) else None
        if isinstance(current, dict) and isinstance(current.get("name"), str):
            names.add(current["name"])
        aliases[model_id] = names
    return aliases


def _reconcile_routerai_model_labels(state_dir: Path, *, check: bool, desired_config=None) -> int:
    """Update only known managed RouterAI display names, preserving custom names and fields."""
    repo_root = Path(__file__).resolve().parent
    config_path = _default_paths()["config"] / "opencode.jsonc"
    if not config_path.is_file():
        return 0

    reporter = Reporter()
    manifest_path = state_dir / "manifest.json"
    manifest, error, _migration_pending = load_manifest(manifest_path)
    if error:
        reporter.add("RouterAI model labels", STATE_CONFLICT, f"cannot load ownership manifest: {error}")
        reporter.render()
        return 2
    previous = manifest.get("managed_files", {}).get("OpenCode config")
    if not isinstance(previous, dict):
        return 0

    try:
        current_data = config_path.read_bytes()
        if previous.get("path") != str(config_path):
            return 0
        existing, parse_error, has_jsonc_features = parse_jsonc_object(current_data)
        if parse_error or existing is None:
            return 0
        if previous.get("mode") in OPENCODE_SEMANTIC_MODES:
            managed_drift, drift_error = inspect_managed_opencode_paths(existing, previous)
            if drift_error:
                reporter.add("RouterAI model labels", STATE_CONFLICT, f"cannot validate semantic ownership: {drift_error}")
                reporter.render()
                return 2
            if managed_drift:
                reporter.add(
                    "RouterAI model labels",
                    STATE_CONFLICT,
                    "managed OpenCode paths were modified; model labels preserved until routing/config ownership is resolved: "
                    + ", ".join(managed_drift),
                )
                reporter.render()
                return 2
        elif previous.get("mode") not in (None, "merged-json", "merged-json-sibling-provider"):
            reporter.add("RouterAI model labels", STATE_CONFLICT, "unsupported OpenCode ownership mode")
            reporter.render()
            return 2
        elif previous.get("sha256") != sha256_bytes(current_data):
            return 0
        if desired_config is None:
            desired_config = setup_profiles.load_config()
        aliases = _managed_model_aliases(repo_root, desired_config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        reporter.add("RouterAI model labels", STATE_CONFLICT, f"cannot load managed model policy: {exc}")
        reporter.render()
        return 2

    providers = existing.get("provider")
    if not isinstance(providers, dict):
        return 0
    routerai = providers.get("routerai")
    if not isinstance(routerai, dict):
        return 0
    models = routerai.get("models")
    if not isinstance(models, dict):
        return 0
    target_models = desired_config.get("models")
    if not isinstance(target_models, dict):
        reporter.add("RouterAI model labels", STATE_CONFLICT, "config_data.json models is not an object")
        reporter.render()
        return 2

    changed_ids: list[str] = []
    custom_ids: list[str] = []
    for model_id, target_spec in target_models.items():
        current_spec = models.get(model_id)
        if not isinstance(current_spec, dict) or not isinstance(target_spec, dict):
            continue
        current_name = current_spec.get("name")
        target_name = target_spec.get("name")
        if not isinstance(current_name, str) or not isinstance(target_name, str) or current_name == target_name:
            continue
        if current_name not in aliases.get(model_id, set()):
            custom_ids.append(model_id)
            continue
        current_spec["name"] = target_name
        changed_ids.append(model_id)

    if not changed_ids:
        if custom_ids:
            reporter.add(
                "RouterAI model labels",
                STATE_INFO,
                f"custom labels preserved for {len(custom_ids)} curated model(s)",
            )
            reporter.render()
        return 0

    if has_jsonc_features:
        reporter.add(
            "RouterAI model labels",
            STATE_CONFLICT,
            "managed OpenCode JSONC needs model-label changes but contains comments/trailing commas; formatting preserved",
        )
        reporter.render()
        return 2

    if check:
        reporter.add(
            "RouterAI model labels",
            STATE_OUTDATED,
            f"{len(changed_ids)} managed label(s) differ; ordinary apply will update only recognized managed names",
        )
        reporter.render()
        return 0

    backup = backup_file(config_path, state_dir, "OpenCode config")
    updated = (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        if config_path.read_bytes() != current_data or load_manifest(manifest_path)[0] != manifest:
            raise ValueError("config or manifest changed during label update")
        atomic_write(config_path, updated)
        previous = dict(previous)
        previous["sha256"] = sha256_bytes(updated)
        manifest["managed_files"]["OpenCode config"] = previous
        save_manifest(manifest_path, manifest)
    except (OSError, ValueError) as exc:
        reporter.add("RouterAI model labels", STATE_FAILED, f"cannot persist managed labels: {exc}")
        reporter.render()
        return 2

    detail = f"updated {len(changed_ids)} managed label(s); custom names preserved; backup: {backup}"
    if custom_ids:
        detail += f"; custom labels preserved for {len(custom_ids)} curated model(s)"
    reporter.add("RouterAI model labels", STATE_CONFIGURED, detail)
    reporter.render()
    return 0


def _urlopen_bytes(url: str, *, max_bytes: int) -> bytes:
    last_error: BaseException | None = None
    for _attempt in range(2):
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "agent-toolchain-self-update/1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                length = response.headers.get("Content-Length")
                if length is not None:
                    try:
                        if int(length) > max_bytes:
                            raise SelfUpdateError(f"remote payload is too large: {length} bytes")
                    except ValueError:
                        pass
                data = response.read(max_bytes + 1)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead) as exc:
            last_error = exc
            continue
        if len(data) > max_bytes:
            raise SelfUpdateError(f"remote payload exceeds safety limit: {max_bytes} bytes")
        return data
    assert last_error is not None
    raise SelfUpdateError(f"download failed for {url} after 2 attempts: {last_error}") from last_error


def _resolve_update_sha() -> str:
    try:
        payload = json.loads(_urlopen_bytes(_GITHUB_API_BRANCH, max_bytes=1024 * 1024).decode("utf-8"))
        sha = payload["commit"]["sha"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SelfUpdateError(f"cannot resolve {UPDATE_REPOSITORY} {UPDATE_BRANCH}: {exc}") from exc
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise SelfUpdateError(f"GitHub returned an invalid commit SHA: {sha!r}")
    return sha


def _extract_update_archive(data: bytes, destination: Path) -> Path:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SelfUpdateError(f"downloaded GitHub archive is not a valid ZIP: {exc}") from exc
    roots: set[str] = set()
    extracted_bytes = 0
    destination = destination.resolve()
    with archive:
        members = archive.infolist()
        if len(members) > _UPDATE_MAX_MEMBERS:
            raise SelfUpdateError(f"GitHub archive contains too many members: {len(members)}")
        declared_bytes = sum(info.file_size for info in members if not info.is_dir())
        if declared_bytes > _UPDATE_MAX_EXTRACTED_BYTES:
            raise SelfUpdateError(f"GitHub archive expands beyond safety limit: {declared_bytes} bytes")
        for info in members:
            if "\\" in info.filename:
                raise SelfUpdateError(f"unsafe archive member uses backslash separators: {info.filename!r}")
            posix = PurePosixPath(info.filename)
            if not posix.parts or posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
                raise SelfUpdateError(f"unsafe archive member: {info.filename!r}")
            roots.add(posix.parts[0])
            file_type = (info.external_attr >> 16) & 0o170000
            if file_type == 0o120000:
                raise SelfUpdateError(f"symlink is not allowed in update archive: {info.filename}")
            target = destination.joinpath(*posix.parts).resolve(strict=False)
            if not target.is_relative_to(destination):
                raise SelfUpdateError(f"archive member escapes extraction root: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as source, target.open("wb") as sink:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    extracted_bytes += len(chunk)
                    if extracted_bytes > _UPDATE_MAX_EXTRACTED_BYTES:
                        raise SelfUpdateError(
                            f"GitHub archive extracted data exceeds safety limit: {_UPDATE_MAX_EXTRACTED_BYTES} bytes"
                        )
                    sink.write(chunk)
    if len(roots) != 1:
        raise SelfUpdateError(f"GitHub archive must contain exactly one root directory, got {sorted(roots)!r}")
    root = destination / next(iter(roots))
    if not (root / "bootstrap_core.py").is_file():
        raise SelfUpdateError("GitHub archive does not contain bootstrap_core.py")
    return root


def _installed_core_fingerprint(core: Path) -> str:
    digest = hashlib.sha256()
    try:
        # New publications always use the payload in the marker.
        for relative in _PRE_BUNDLE_CORE_FILES:
            path = core / relative
            if not path.is_file():
                raise SelfUpdateError(f"installed core payload is incomplete: {path}")
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        for tree in _CORE_REQUIRED_TREES:
            base = core / tree
            if not base.is_dir():
                raise SelfUpdateError(f"installed core payload directory is missing: {base}")
            for path in sorted(base.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    relative = path.relative_to(core).as_posix()
                    digest.update(relative.encode("utf-8"))
                    digest.update(b"\0")
                    digest.update(path.read_bytes())
                    digest.update(b"\0")
    except OSError as exc:
        raise SelfUpdateError(f"cannot validate installed core payload: {exc}") from exc
    return digest.hexdigest()


def _installed_core_fingerprint_from_payload(core: Path, payload: object) -> str:
    if not isinstance(payload, list) or not payload:
        raise SelfUpdateError("installed core ownership payload is invalid")
    digest = hashlib.sha256()
    seen: set[str] = set()
    try:
        for item in payload:
            if not isinstance(item, dict):
                raise SelfUpdateError("installed core ownership payload entry is invalid")
            relative = item.get("path")
            expected = item.get("sha256")
            if not isinstance(relative, str) or not isinstance(expected, str):
                raise SelfUpdateError("installed core ownership payload entry is invalid")
            if "\\" in relative or len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
                raise SelfUpdateError(f"installed core ownership payload entry is invalid: {relative!r}")
            posix = PurePosixPath(relative)
            if posix.is_absolute() or not posix.parts or any(part in {"", ".", ".."} for part in posix.parts):
                raise SelfUpdateError(f"installed core ownership payload path is unsafe: {relative!r}")
            normalized = posix.as_posix()
            if normalized in seen:
                raise SelfUpdateError(f"installed core ownership payload path is duplicated: {normalized}")
            seen.add(normalized)
            path = core.joinpath(*posix.parts)
            if path.is_symlink() or not path.is_file():
                raise SelfUpdateError(f"installed core payload is incomplete: {path}")
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != expected:
                raise SelfUpdateError(f"installed core managed file was modified: {path}")
            digest.update(normalized.encode("utf-8"))
            digest.update(b"\0")
            digest.update(content)
            digest.update(b"\0")
    except OSError as exc:
        raise SelfUpdateError(f"cannot validate installed core payload: {exc}") from exc
    return digest.hexdigest()


def _owned_installed_core() -> dict[str, object]:
    core = Path(__file__).resolve().parent
    if core.is_symlink():
        raise SelfUpdateError(f"installed core path is a symlink; refusing self-update: {core}")
    marker_path = core / ".agent-toolchain-managed-core.json"
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SelfUpdateError(
            "toolchainctl update is supported only from an installed managed core; run bootstrap first"
        ) from exc
    fingerprint = marker.get("fingerprint")
    if marker.get("schema") != 1 or marker.get("owner") != PRODUCT or not isinstance(fingerprint, str):
        raise SelfUpdateError(f"installed core ownership marker is invalid: {marker_path}")
    payload = marker.get("payload")
    actual = (
        _installed_core_fingerprint_from_payload(core, payload)
        if payload is not None
        else _installed_core_fingerprint(core)
    )
    if actual != fingerprint:
        raise SelfUpdateError(
            "installed core payload differs from its ownership fingerprint; local changes are preserved and update is blocked"
        )
    return marker


def _run_self_update(*, apply_after: bool) -> int:
    try:
        before = _owned_installed_core()
        sha = _resolve_update_sha()
        archive_url = _GITHUB_ARCHIVE_PREFIX + sha
        archive_data = _urlopen_bytes(archive_url, max_bytes=_UPDATE_MAX_ARCHIVE_BYTES)
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-update-") as temporary:
            source_root = _extract_update_archive(archive_data, Path(temporary))
            env = dict(os.environ)
            env["AGENT_TOOLCHAIN_UPDATE_REF"] = sha
            completed = subprocess.run(
                [sys.executable, "-B", str(source_root / "bootstrap_core.py")],
                env=env,
                check=False,
            )
            if completed.returncode != 0:
                raise SelfUpdateError(f"bootstrap of GitHub ref {sha} failed with exit code {completed.returncode}")
        after = _owned_installed_core()
    except SelfUpdateError as exc:
        print(f"modified/conflict  agent-toolchain update  {exc}", file=sys.stderr)
        return 2

    state = "up-to-date" if before.get("fingerprint") == after.get("fingerprint") else "configured"
    print(f"{state:<18}agent-toolchain update  {UPDATE_REPOSITORY}@{sha}")
    if not apply_after:
        return 0

    installed_tool = Path(__file__).resolve().parent / "toolchainctl.py"
    completed = subprocess.run([sys.executable, "-B", str(installed_tool), "apply"],
                               env={**os.environ, "AGENT_TOOLCHAIN_REFRESH_MODELS": "1"}, check=False)
    return int(completed.returncode)


def _non_elevated() -> bool:
    if os.name != "nt":
        return os.geteuid() != 0
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        elevated, length = wintypes.DWORD(), wintypes.DWORD()
        if not advapi.GetTokenInformation(token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        return elevated.value == 0
    finally:
        kernel.CloseHandle(token)


def _bootstrap_access_check() -> int:
    """Private, read-only probe called through the published entrypoint."""
    try:
        marker = _owned_installed_core()
        evidence = {"core": str(Path(__file__).resolve().parent),
                    "fingerprint": marker["fingerprint"], "non_elevated": _non_elevated()}
    except (OSError, SelfUpdateError, ValueError, TypeError, AttributeError):
        print("failed            toolchainctl core access probe", file=sys.stderr)
        return 2
    print(json.dumps(evidence, ensure_ascii=True, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ["--bootstrap-access-check"]:
        return _bootstrap_access_check()
    arguments = sys.argv[1:] if argv is None else argv
    if arguments not in (["--version"], ["--help"], ["-h"]):
        print(_version_text(), file=sys.stderr)
    args = build_parser().parse_args(arguments)
    if args.command == "profile":
        return setup_profiles.run(args)
    if args.command == "models":
        try:
            state, status, _ = prepare_state(check=True)
            return setup_models.run(args, _default_paths()["config"], state, status)
        except (StateMigrationError, OSError, ValueError) as exc:
            print(f"Модели OpenCode — {exc}", file=sys.stderr)
            return 2
    if args.command == "agents":
        if args.agents_command == "adopt-model":
            return _run_agent_adopt_model(args)
        return setup_agent_inventory.run_cli(args, config_dir=_default_paths()["config"])
    if args.command == "project-profile":
        return setup_project_profile.run(args)
    if args.command == "workspace-trust":
        return setup_workspace_trust.run_cli(args)
    if args.command == "p0":
        if sys.platform != "linux":
            print(f"modified/conflict  p0 {args.p0_command}  PILOT_PLATFORM_UNSUPPORTED", file=sys.stderr)
            return 2
        if args.p0_command == "enable":
            try:
                result = p0_enable.enable(workspace=args.workspace)
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 0
            except (p0_enable.EnableConflict, p0_control.ControlConflict,
                    p0_enable.source.SourceConflict, p0_enable.pilot.PilotDeploymentError,
                    OSError) as exc:
                code = str(exc) if not isinstance(exc, OSError) else "P0_IO_CONFLICT"
                print(f"modified/conflict  p0 enable  {code}", file=sys.stderr)
                return 2
        if args.p0_command in {"status", "disable"}:
            try:
                config_dir, data_dir, state_dir, cache_root = p0_control.canonical_paths(args.workspace)
                operation = p0_control.status if args.p0_command == "status" else p0_control.disable
                result = operation(config_dir=config_dir, data_dir=data_dir,
                                   state_dir=state_dir, cache_root=cache_root)
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 0
            except (p0_control.ControlConflict, OSError) as exc:
                code = str(exc) if isinstance(exc, p0_control.ControlConflict) else "P0_IO_CONFLICT"
                print(f"modified/conflict  p0 {args.p0_command}  {code}", file=sys.stderr)
                return 2
        try:
            owned = p0_metrics.active_artifact(default_state_dir(resolve_override=False))
            if args.artifact_id:
                artifact_id = args.artifact_id
                expected_version = owned[1] if owned and owned[0] == artifact_id else None
                expected_native = owned[2] if owned and owned[0] == artifact_id else None
            elif owned:
                artifact_id, expected_version, expected_native = owned
            else:
                print(json.dumps({"status": "no_data", "reason": "no_active_artifact"}))
                return 0
            result = p0_metrics.read_metrics(
                home=Path.home(), artifact_id=artifact_id,
                expected_version=expected_version, expected_native_id=expected_native,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except p0_metrics.MetricsConflict as exc:
            print(f"modified/conflict  p0 metrics  {exc}", file=sys.stderr)
            return 2
    if args.command == "updates":
        return _updates_phase(args)
    if args.command == "update":
        return _run_self_update(apply_after=bool(args.apply))
    if args.command == "diff":
        return _run_diff(args)
    if args.command == "adopt":
        return _run_adopt(args)
    if args.command == "yc-guard":
        return setup_yc_transitional_guard.run_cli(args)
    if args.command == "yc-owner":
        if args.yc_owner_command in {"stage", "apply", "read"}:
            try:
                _owned_installed_core()
            except (SelfUpdateError, OSError, ValueError):
                print("YC_OWNER_MANAGED_CORE_REQUIRED", file=sys.stderr)
                return 2
        return setup_yc_owner_component.run_cli(args)

    check = args.command == "check"
    try:
        plan = setup_profiles.current_plan()
        root = Path(__file__).resolve().parent
        try:
            has_bundles = setup_core.bundles.check_source(root)
        except (OSError, ValueError, RecursionError) as exc:
            print(f"modified/conflict  встроенные навыки  {exc}", file=sys.stderr)
            return 2
        if not check and has_bundles:
            # Reject a conflicting bundle before state import, dependencies or tools.
            preview_state, _, _ = prepare_state(check=True)
            preview, error, _ = load_manifest(preview_state / "manifest.json")
            if error:
                raise StateMigrationError(error)
            try:
                setup_core.bundles.plan(root, _skills_path(), preview)
            except (OSError, ValueError, RecursionError) as exc:
                print(f"modified/conflict  встроенные навыки  {exc}", file=sys.stderr)
                return 2
        if not check and args.install_needed:
            # Do not import legacy state before prerequisites succeed. Check again
            # afterwards because installation may take time or prompt the user.
            prepare_state(check=True)
            prereq_rc = _install_needed_prerequisites()
            if prereq_rc != 0:
                return prereq_rc
        state_dir, migration_state, migration_detail = prepare_state(check=check)
    except setup_profiles.ProfileError as exc:
        print(f"modified/conflict  agent-toolchain  {exc}", file=sys.stderr)
        return 2
    except StateMigrationError as exc:
        print(f"modified/conflict  agent-toolchain state migration  {exc}", file=sys.stderr)
        return 2

    if migration_detail and migration_state:
        print(f"{migration_state:<18}agent-toolchain state migration  {migration_detail}")

    managed_rc = _managed_phase(state_dir, plan=plan, check=check,
                                skip_install=bool(args.skip_dependency_install), force=bool(args.force))
    if managed_rc != 0 and not check:
        return managed_rc

    core_rc = int(setup_core.main(_core_argv(args, state_dir), managed_config=plan.config))
    if core_rc != 0 and not check:
        return core_rc

    labels_rc = _reconcile_routerai_model_labels(state_dir, check=check, desired_config=plan.config)
    if not check and labels_rc == 0 and os.environ.get("AGENT_TOOLCHAIN_REFRESH_MODELS") == "1":
        setup_model_catalog.refresh_models(setup_models.recommendations(plan.config["config_defaults"]))
    return 2 if managed_rc != 0 or labels_rc != 0 or core_rc != 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
