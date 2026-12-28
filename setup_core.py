#!/usr/bin/env python3
"""Idempotent OpenCode environment reconciler used by Windows/Linux wrappers."""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import setup_builtin_skills as bundles
from setup_lib import (
    Reporter,
    STATE_CONFIGURED,
    STATE_CONFLICT,
    STATE_FAILED,
    STATE_MISSING,
    STATE_OK,
    STATE_OUTDATED,
    STATE_SKIPPED,
    atomic_write,
    backup_file,
    inspect_repo,
    parse_jsonc_object,
    reconcile_agents_file,
    reconcile_file,
    reconcile_repo,
    resolve_credential_path,
    routerai_file_credential,
    routerai_provider,
    run,
    sha256_bytes,
    unique_json_object,
    validate_skill,
)
from setup_manifest import MANIFEST_SCHEMA, load_manifest, save_manifest
from setup_migration import reconcile_opencode_config
from setup_agent_roles import desired_role_models, reconcile_adopted_agent_models, reconcile_managed_role_templates
from setup_runtime import ensure_agent_safe_runtime, ensure_ssh_relay_runtime, reconcile_npm
from setup_tools import parse_tool_specs

LEGACY_AGENTS = """# Global OpenCode instructions

- Never expose secrets, tokens, passwords, or API keys.
- Do not scan .git, node_modules, build output, caches, or logs without a reason.
- Prefer concise, structured answers.
"""

_AGENT_SAFE_LEGACY_EGG_INFO_PREFIX = "src/agent_safe.egg-info/"
_ROUTERAI_LEGACY_PLACEHOLDER = b"your-routerai-api-key-here\n"
_MANAGED_CREDENTIAL_MODES = frozenset({"managed-path", "legacy-managed-path"})


def render_config(template_path: Path, api_key_file: Path | None, *, defaults=None) -> bytes:
    template = template_path.read_text(encoding="utf-8")
    if defaults is None:
        defaults = json.loads((template_path.parent.parent / "config_data.json").read_text(
            encoding="utf-8"))["config_defaults"]
    data = json.loads(template)
    for field in ("model", "small_model"):
        data[field] = defaults[field]
    for name, spec in data["agent"].items():
        spec["model"] = defaults["agent_models"][name]
    options = data["provider"]["routerai"]["options"]
    if options.get("apiKey") != "{file:__ROUTERAI_API_KEY_FILE__}":
        raise ValueError("RouterAI credential field is missing or ambiguous in the config template")
    if api_key_file is None:
        del options["apiKey"]
    else:
        options["apiKey"] = "{file:" + str(api_key_file) + "}"
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Reconcile managed OpenCode environment components safely.")
    p.add_argument("--check", action="store_true", help="report only; do not change files or repositories")
    p.add_argument("--force", action="store_true", help="backup and replace locally modified managed content")
    p.add_argument("--repo-root", default=str(Path(__file__).resolve().parent))
    p.add_argument("--config-dir", required=True)
    p.add_argument("--stash-dir", required=True,
                   help="legacy credential location for direct setup_core callers")
    p.add_argument("--credential-dir",
                   help="canonical credential directory for fresh installs; wrappers use <config-dir>/credentials")
    p.add_argument("--skills-dir", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--projects-dir", required=True)
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--skip-package-install", action="store_true")
    p.add_argument("--skip-dependency-install", action="store_true")
    p.add_argument("--ssh-relay-url")
    p.add_argument("--agent-safe-url")
    return p


def _credential_from_manifest(manifest: dict, config_dir: Path) -> tuple[Path | None, str | None]:
    credentials = manifest.get("credentials")
    if not isinstance(credentials, dict):
        return None, None
    routerai = credentials.get("routerai")
    if not isinstance(routerai, dict):
        return None, None
    path = routerai.get("path")
    mode = routerai.get("mode")
    if not isinstance(path, str) or not path:
        return None, None
    return resolve_credential_path(path, config_dir), str(mode or "external-file")


def _record_credential(manifest: dict, path: Path, mode: str) -> bool:
    credentials = manifest.setdefault("credentials", {})
    desired = {"provider": "routerai", "mode": mode, "path": str(path)}
    if credentials.get("routerai") == desired:
        return False
    credentials["routerai"] = desired
    return True


def _has_nonfile_routerai_credential(config: dict | None) -> bool:
    """Return True when an existing RouterAI apiKey is present but is not {file:...}.

    Such values may be inline secrets or another credential mechanism. The setup must
    never print, migrate, or replace them automatically with a placeholder file.
    """
    if config is None:
        return False
    routerai = routerai_provider(config)
    if routerai is None:
        return False
    options = routerai.get("options")
    if not isinstance(options, dict) or "apiKey" not in options:
        return False
    return routerai_file_credential(config) is None


def _managed_credential_is_legacy_placeholder(path: Path, mode: str | None) -> bool:
    """Recognize only the exact placeholder written by older opencode_setup versions."""
    if mode not in _MANAGED_CREDENTIAL_MODES or path.is_symlink():
        return False
    try:
        with path.open("rb") as stream:
            return stream.read(len(_ROUTERAI_LEGACY_PLACEHOLDER) + 1) == _ROUTERAI_LEGACY_PLACEHOLDER
    except OSError:
        return False


def _agent_safe_legacy_metadata_only(path: Path) -> bool:
    """Recognize only the setuptools metadata created by the legacy editable install."""
    if not (path / ".git").exists():
        return False
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    status = run(["git", "status", "--porcelain=v1", "--untracked-files=all"], cwd=path, env=env)
    if status.returncode != 0:
        return False
    saw_legacy_metadata = False
    for line in status.stdout.splitlines():
        if line.startswith("?? "):
            normalized = line[3:].replace("\\", "/")
            if normalized.startswith(_AGENT_SAFE_LEGACY_EGG_INFO_PREFIX):
                saw_legacy_metadata = True
                continue
        if line.strip():
            return False
    return saw_legacy_metadata


def _agent_safe_remote_differs(path: Path, branch: str) -> bool:
    local = run(["git", "rev-parse", "HEAD"], cwd=path)
    remote = run(["git", "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}"], cwd=path)
    if local.returncode != 0 or remote.returncode != 0 or not remote.stdout.strip():
        return False
    return local.stdout.strip() != remote.stdout.split()[0]


def reconcile_agent_safe_repo(*, component: str, path: Path, url: str, branch: str,
                              reporter: Reporter, check: bool) -> tuple[bool, str]:
    """Recover the one legacy self-conflict caused by editable-install egg-info."""
    state, _ = inspect_repo(path, url, branch)
    legacy_recovery = (
        state == STATE_CONFLICT
        and _agent_safe_legacy_metadata_only(path)
        and _agent_safe_remote_differs(path, branch)
    )
    if not legacy_recovery:
        return reconcile_repo(
            component=component, path=path, url=url, branch=branch,
            reporter=reporter, check=check,
        )

    if check:
        reporter.add(
            component,
            STATE_OUTDATED,
            "legacy editable-install egg-info is the only local artifact; обычный apply выполнит безопасный "
            "ff-only recovery автоматически без удаления файлов",
        )
        return True, STATE_OUTDATED

    pull = run(["git", "pull", "--ff-only", "origin", branch], cwd=path)
    if pull.returncode != 0:
        reporter.add(
            component,
            STATE_FAILED,
            "не удалось выполнить ff-only recovery; repository и generated metadata сохранены",
        )
        return False, STATE_CONFLICT

    final_state, detail = inspect_repo(path, url, branch)
    if final_state != STATE_OK:
        reporter.add(
            component,
            STATE_FAILED,
            "ff-only recovery выполнен, но итоговое состояние repository не подтверждено: " + detail,
        )
        return False, STATE_CONFLICT
    reporter.add(
        component,
        STATE_CONFIGURED,
        "безопасный ff-only recovery применён; legacy generated metadata не удалялась; итоговая проверка: " + detail,
    )
    return True, STATE_OK


def _config_snapshot(path: Path) -> bytes | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("not a regular file")
    return path.read_bytes() if path.exists() else None


_CLI_PROGRESS = {"session": ("thinking",), "mini": ("thinking", "tools")}
_CLI_COMPONENT = "OpenCode cli.json"


def _cli_progress_target(current: bytes | None) -> bytes:
    """Manage just the three visibility switches, never the entire CLI config."""
    data = ({"$schema": "https://opencode.ai/v2/cli.json"} if current is None else
            json.loads(current.decode("utf-8-sig"), object_pairs_hook=unique_json_object))
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    changed = False
    for section, keys in _CLI_PROGRESS.items():
        settings = data.setdefault(section, {})
        if not isinstance(settings, dict):
            raise ValueError("expected a settings object")
        for key in keys:
            if key in settings and settings[key] not in ("show", "hide"):
                raise ValueError("unknown visibility setting")
            if settings.get(key) != "show":
                settings[key] = "show"
                changed = True
    # Keep already configured files byte-for-byte, including user formatting.
    rendered = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    return current if current is not None and not changed else rendered


def _reconcile_cli_progress(path: Path, current: bytes | None, target: bytes, *,
                            state_dir: Path, reporter: Reporter, check: bool) -> None:
    detail = "session.thinking, mini.thinking, mini.tools → show"
    if current == target:
        reporter.add(_CLI_COMPONENT, STATE_OK, detail)
    elif check:
        reporter.add(_CLI_COMPONENT, STATE_MISSING if current is None else STATE_OUTDATED, detail)
    else:
        try:
            if _config_snapshot(path) != current:
                reporter.add(_CLI_COMPONENT, STATE_CONFLICT, "cli.json изменился во время установки; повторите check")
                return
            if current is not None:
                detail += f"; backup: {backup_file(path, state_dir, _CLI_COMPONENT)}"
            atomic_write(path, target, preserve_mode=True)
        except OSError:
            reporter.add(_CLI_COMPONENT, STATE_FAILED, f"не удалось сохранить настройки: {path}")
            return
        reporter.add(_CLI_COMPONENT, STATE_CONFIGURED, detail)


def main(argv: list[str] | None = None, *, managed_config=None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    config_dir = Path(args.config_dir).expanduser().resolve()
    stash_dir = Path(args.stash_dir).expanduser().resolve()
    credential_dir = (Path(args.credential_dir).expanduser().resolve()
                      if args.credential_dir else stash_dir)
    skills_dir = Path(args.skills_dir).expanduser().resolve()
    state_dir = Path(args.state_dir).expanduser().resolve()
    projects_dir = Path(args.projects_dir).expanduser().resolve()
    manifest_path = state_dir / "manifest.json"

    config = managed_config
    if config is None:
        config = json.loads((repo_root / "config_data.json").read_text(encoding="utf-8"))
    env_cfg = config["managed_environment"]
    if managed_config is None:
        ssh_spec = env_cfg["dependencies"]["ssh_relay"]
        safe_spec = env_cfg["dependencies"]["agent_safe"]
        ssh_url = args.ssh_relay_url or os.environ.get("OPENCODE_SETUP_SSH_RELAY_URL") or ssh_spec["repo"]
        safe_url = args.agent_safe_url or os.environ.get("OPENCODE_SETUP_AGENT_SAFE_URL") or safe_spec["repo"]

    reporter = Reporter()
    if env_cfg.get("manifest_schema") != MANIFEST_SCHEMA:
        reporter.add(
            "manifest schema policy",
            STATE_CONFLICT,
            f"config_data.json requires manifest schema {env_cfg.get('manifest_schema')!r}; runtime supports {MANIFEST_SCHEMA}",
        )
        reporter.render()
        return 2
    _tool_specs, tool_spec_error = parse_tool_specs(env_cfg)
    if tool_spec_error:
        reporter.add("ToolSpec registry", STATE_CONFLICT, tool_spec_error)
        reporter.render()
        return 2

    manifest, manifest_error, manifest_migration_pending = load_manifest(manifest_path)
    if manifest_error:
        reporter.add("ownership manifest", STATE_CONFLICT, manifest_error)
        reporter.render()
        return 2
    bundle_root = Path(args.skills_dir).expanduser().absolute()
    try:
        changes = bundles.plan(repo_root, bundle_root, manifest)
    except (OSError, ValueError, RecursionError) as exc:
        reporter.add("встроенные навыки", STATE_CONFLICT, str(exc))
        reporter.render()
        return 2
    if args.check:
        for path, change in changes.items():
            state = STATE_MISSING if change.current is None and change.content is not None else STATE_OUTDATED
            action = "удалить прежний файл" if change.content is None else "установить файл"
            if change.personal:
                action = "оставить личный файл без регистрации"
            reporter.add(bundles.PREFIX + path, state, f"{action}: {change.destination}")
    initial_manifest = copy.deepcopy(manifest)
    if manifest_migration_pending:
        if args.check:
            reporter.add(
                "ownership manifest schema",
                STATE_OUTDATED,
                "schema 1 распознана; обычный apply мигрирует manifest в schema 2 без удаления существующих metadata",
            )
        else:
            reporter.add(
                "ownership manifest schema",
                STATE_CONFIGURED,
                "schema 1 мигрирована в памяти в schema 2; результат будет сохранён после reconciliation",
            )

    if args.check:
        reconcile_npm(config_dir, config, reporter, True, args.skip_package_install)

    manifest_changed = manifest_migration_pending
    config_path = config_dir / "opencode.jsonc"
    existing_config = None
    config_parse_error = None
    existing_has_jsonc_features = False
    existing_file_ref = None
    existing_nonfile_credential = False

    def stop_before_npm() -> int:
        if not args.check:
            reporter.add("OpenCode plugin", STATE_SKIPPED,
                         "установка пакетов и настройка ролей остановлены до устранения конфликта OpenCode")
        reporter.render()
        return 2

    cli_path = config_dir / "cli.json"
    try:
        initial_cli = _config_snapshot(cli_path)
        target_cli = _cli_progress_target(initial_cli)
    except (OSError, ValueError, RecursionError):
        reporter.add(_CLI_COMPONENT, STATE_CONFLICT,
                     f"проверьте обычный JSON-файл без повторяющихся ключей и настройки session/mini: {cli_path}")
        if not args.check:
            return stop_before_npm()
    else:
        if args.check:
            _reconcile_cli_progress(cli_path, initial_cli, target_cli, state_dir=state_dir, reporter=reporter, check=True)

    try:
        initial_config = _config_snapshot(config_path)
    except OSError:
        reporter.add("OpenCode config", STATE_CONFLICT, "нужен обычный доступный файл opencode.jsonc")
        return stop_before_npm()
    if initial_config is not None:
        existing_config, config_parse_error, existing_has_jsonc_features = parse_jsonc_object(initial_config)
        if existing_config is not None:
            existing_file_ref = routerai_file_credential(existing_config)
            existing_nonfile_credential = _has_nonfile_routerai_credential(existing_config)

    previous_config = manifest["managed_files"].get("OpenCode config")
    existing_provider = existing_config.get("provider") if isinstance(existing_config, dict) else None
    existing_routerai = routerai_provider(existing_config) if isinstance(existing_config, dict) else None
    existing_provider_present = isinstance(existing_config, dict) and "provider" in existing_config
    compatible_provider_shape = not existing_provider_present or isinstance(existing_provider, dict)
    compatible_existing = (
        existing_config is not None
        and compatible_provider_shape
        and (existing_routerai is not None or not existing_has_jsonc_features)
    )
    config_can_be_managed = (not config_path.exists()) or previous_config is not None or compatible_existing

    manifest_credential, manifest_mode = _credential_from_manifest(manifest, config_dir)
    api_key_file: Path | None = None
    credential_mode: str | None = None
    if existing_nonfile_credential:
        pass
    elif existing_file_ref:
        referenced = resolve_credential_path(existing_file_ref, config_dir)
        api_key_file = referenced
        if manifest_credential is not None and referenced == manifest_credential:
            credential_mode = manifest_mode or "external-file"
        else:
            credential_mode = "external-file"
    elif manifest_credential is not None:
        api_key_file = manifest_credential
        credential_mode = manifest_mode or "external-file"
    elif config_can_be_managed and config_parse_error is None:
        if args.credential_dir:
            api_key_file = credential_dir / "routerai-api-key.txt"
            credential_mode = "managed-path"
        else:
            api_key_file = stash_dir / "api-key.txt"
            credential_mode = "legacy-managed-path"

    if api_key_file is not None:
        if not args.check:
            manifest_changed |= _record_credential(manifest, api_key_file, credential_mode or "external-file")
        key_present = api_key_file.is_file()
        config_key_file = api_key_file if key_present or credential_mode == "external-file" else None
        config_data = render_config(repo_root / "templates" / "opencode.jsonc", config_key_file,
                                    defaults=config["config_defaults"])

        config_args = dict(
            destination=config_path, desired_data=config_data,
            source_label="opencode_setup:managed-merge:templates/opencode.jsonc",
            manifest=manifest, force=args.force, state_dir=state_dir,
        )

        if not args.check:
            # Use the same ownership and JSONC rules before chmod, npm and role publication.
            preview = Reporter()
            try:
                reconcile_opencode_config(**config_args, reporter=preview, check=True)
            except OSError:
                reporter.add("OpenCode config", STATE_CONFLICT, "не удалось проверить конфигурацию перед установкой")
                return stop_before_npm()
            if preview.has_conflict:
                reporter.results.extend(preview.results)
                return stop_before_npm()

    if api_key_file is None:
        if existing_nonfile_credential:
            detail = "existing RouterAI apiKey is not a {file:...} reference; preserved without reading or creating a placeholder"
        elif config_parse_error:
            detail = f"cannot determine credential because existing config is not safely mergeable: {config_parse_error}"
        elif existing_config is not None and existing_routerai is None and existing_has_jsonc_features:
            detail = "existing config has another provider but contains comments/trailing commas; no credential created until config can be migrated safely"
        else:
            detail = "existing config is not safely adoptable for RouterAI; no unused placeholder created"
        reporter.add("RouterAI credential", STATE_CONFLICT, detail)
    elif api_key_file.exists():
        if api_key_file.is_file():
            if _managed_credential_is_legacy_placeholder(api_key_file, credential_mode):
                reporter.add(
                    "RouterAI credential",
                    STATE_MISSING,
                    f"MANUAL ACTION REQUIRED: служебная заглушка предыдущей версии не является API key; "
                    f"запишите реальный ключ RouterAI: {api_key_file}",
                )
            else:
                mode_detail = "external file referenced by config" if credential_mode == "external-file" else "existing credential file"
                if credential_mode != "external-file" and os.name != "nt":
                    try:
                        current_mode = stat.S_IMODE(api_key_file.stat().st_mode)
                    except OSError as exc:
                        reporter.add("RouterAI credential", STATE_CONFLICT,
                                     f"не удалось проверить permissions credential file {api_key_file}: {exc}")
                    else:
                        if current_mode != 0o600:
                            if args.check:
                                reporter.add(
                                    "RouterAI credential",
                                    STATE_OUTDATED,
                                    f"{mode_detail}; bytes preserved: {api_key_file}; permissions {oct(current_mode)}; "
                                    "обычный apply установит permissions 0o600 без изменения содержимого",
                                )
                            else:
                                try:
                                    os.chmod(api_key_file, 0o600)
                                except OSError as exc:
                                    reporter.add(
                                        "RouterAI credential",
                                        STATE_FAILED,
                                        f"не удалось установить permissions 0o600 для {api_key_file}: {exc}; bytes не изменялись",
                                    )
                                else:
                                    reporter.add(
                                        "RouterAI credential",
                                        STATE_CONFIGURED,
                                        f"permissions изменены {oct(current_mode)} -> 0o600; bytes сохранены: {api_key_file}",
                                    )
                        else:
                            reporter.add("RouterAI credential", STATE_OK,
                                         f"{mode_detail}; permissions 0o600; bytes preserved: {api_key_file}")
                else:
                    reporter.add("RouterAI credential", STATE_OK, f"{mode_detail}; bytes preserved: {api_key_file}")
        else:
            reporter.add("RouterAI credential", STATE_CONFLICT, f"path exists but is not a regular file: {api_key_file}")
    else:
        if credential_mode == "external-file":
            state = STATE_MISSING if args.check else STATE_CONFLICT
            reporter.add(
                "RouterAI credential",
                state,
                f"existing config references missing credential. MANUAL ACTION REQUIRED: provision RouterAI credential at "
                f"the existing path: {api_key_file}; no alternate placeholder created",
            )
        else:
            reporter.add(
                "RouterAI credential",
                STATE_MISSING,
                f"MANUAL ACTION REQUIRED: ключ RouterAI не настроен; запишите реальный API key по canonical path: "
                f"{api_key_file}",
            )

    if api_key_file is None:
        reporter.add("OpenCode config", STATE_CONFLICT, "preserved because RouterAI credential path is unresolved")
    if not args.check:
        if reporter.has_conflict:
            return stop_before_npm()

        def unchanged() -> bool:
            try:
                return (_config_snapshot(config_path) == initial_config and
                        _config_snapshot(cli_path) == initial_cli and
                        api_key_file.is_file() == key_present and
                        load_manifest(manifest_path) == (initial_manifest, None, manifest_migration_pending))
            except OSError:
                return False

        if not unchanged():
            reporter.add("OpenCode config", STATE_CONFLICT, "исходные данные изменились перед установкой")
            return stop_before_npm()
        reconcile_npm(config_dir, config, reporter, False, args.skip_package_install)
        if not unchanged():
            reporter.add("OpenCode config", STATE_CONFLICT,
                         "исходные данные изменились во время установки пакетов. Выполните toolchainctl check")
            reporter.render()
            return 2
        if reporter.has_conflict:
            reporter.add("OpenCode config", STATE_SKIPPED, "сначала устраните ошибку установки пакетов")
            reporter.render()
            return 2
        if changes:
            try:
                if bundles.plan(repo_root, bundle_root, initial_manifest) != changes:
                    raise ValueError("Состав или файлы навыков изменились во время установки")
                initial_manifest = bundles.publish(changes, manifest_path, initial_manifest, manifest_migration_pending)
            except (OSError, ValueError, RecursionError) as exc:
                reporter.add("встроенные навыки", STATE_CONFLICT, str(exc))
                reporter.render()
                return 2
            manifest["managed_files"] = copy.deepcopy(initial_manifest["managed_files"])
            manifest.pop(bundles.PENDING, None)
            manifest_migration_pending = False
            for path, change in changes.items():
                action = "удалён" if change.content is None else "установлен"
                if change.personal:
                    action = "оставлен личный файл без регистрации"
                reporter.add(bundles.PREFIX + path, STATE_CONFIGURED, f"{action}: {change.destination}")
    if api_key_file is not None:
        try:
            manifest_changed |= reconcile_opencode_config(**config_args, reporter=reporter, check=args.check)
        except OSError:
            reporter.add("OpenCode config", STATE_CONFLICT, "не удалось сверить файл конфигурации")
        if not args.check and reporter.has_conflict:
            reporter.render()
            return 2

    if not args.check:
        _reconcile_cli_progress(cli_path, initial_cli, target_cli, state_dir=state_dir, reporter=reporter, check=False)

    role_models = desired_role_models(config)
    manifest_changed |= reconcile_adopted_agent_models(
        config_dir=config_dir,
        desired_models=role_models,
        manifest=manifest,
        reporter=reporter,
        check=args.check,
        force=args.force,
        state_dir=state_dir,
    )
    manifest_changed |= reconcile_managed_role_templates(
        repo_root=repo_root,
        policy=config["config_defaults"]["markdown_models"],
        config_dir=config_dir,
        manifest=manifest,
        reporter=reporter,
        check=args.check,
        force=args.force,
        state_dir=state_dir,
    )

    agents_data = (repo_root / "templates" / "AGENTS.md").read_bytes()
    manifest_changed |= reconcile_agents_file(
        destination=config_dir / "AGENTS.md", template_data=agents_data,
        source_label="opencode_setup:templates/AGENTS.md",
        manifest=manifest, reporter=reporter, check=args.check, force=args.force, state_dir=state_dir,
        legacy_hashes=[sha256_bytes(LEGACY_AGENTS.encode("utf-8"))],
    )

    remote_skill = repo_root / "skills" / "remote-long-running" / "SKILL.md"
    valid, detail = validate_skill(remote_skill, "remote-long-running")
    if not valid:
        reporter.add("skill remote-long-running", STATE_CONFLICT, f"source invalid: {detail}")
    else:
        manifest_changed |= reconcile_file(
            component="skill remote-long-running",
            destination=skills_dir / "remote-long-running" / "SKILL.md",
            source_data=remote_skill.read_bytes(),
            source_label="opencode_setup:skills/remote-long-running/SKILL.md",
            manifest=manifest, reporter=reporter, check=args.check, force=args.force, state_dir=state_dir,
        )

    # Only standalone setup uses legacy checkouts. A failed managed source
    # check must not fall back to a developer checkout.
    if managed_config is None and not shutil.which("git"):
        reporter.add(
            "dependency repositories",
            STATE_CONFLICT,
            "git is not available. MANUAL ACTION REQUIRED: install Git and make the git command available in PATH, "
            "then rerun setup",
        )
        ssh_usable = safe_usable = False
        ssh_repo_state = safe_repo_state = STATE_CONFLICT
    elif managed_config is None:
        ssh_repo = projects_dir / ssh_spec["directory"]
        safe_repo = projects_dir / safe_spec["directory"]
        ssh_usable, ssh_repo_state = reconcile_repo(
            component="ssh_relay repository", path=ssh_repo, url=ssh_url,
            branch=ssh_spec["branch"], reporter=reporter, check=args.check,
        )
        safe_usable, safe_repo_state = reconcile_agent_safe_repo(
            component="agent-safe repository", path=safe_repo, url=safe_url,
            branch=safe_spec["branch"], reporter=reporter, check=args.check,
        )

        if ssh_usable:
            ensure_ssh_relay_runtime(ssh_repo, args.python, reporter, args.check, args.skip_dependency_install)
        if safe_usable:
            ensure_agent_safe_runtime(safe_repo, args.python, reporter, args.check, args.skip_dependency_install)

        if ssh_usable:
            source = ssh_repo / ssh_spec["skill"]
            valid, detail = validate_skill(source, "ssh-relay")
            if not valid:
                reporter.add("skill ssh-relay", STATE_CONFLICT, f"source invalid: {detail}")
            elif args.check and ssh_repo_state == STATE_OUTDATED:
                reporter.add(
                    "skill ssh-relay",
                    STATE_OUTDATED,
                    "dependency repository has upstream changes; обычный apply сначала выполнит безопасный ff-only update "
                    "репозитория, затем обновит управляемый skill автоматически",
                )
            else:
                manifest_changed |= reconcile_file(
                    component="skill ssh-relay",
                    destination=skills_dir / "ssh-relay" / "SKILL.md",
                    source_data=source.read_bytes(), source_label="ssh_relay:opencode/skills/ssh-relay/SKILL.md",
                    manifest=manifest, reporter=reporter, check=args.check, force=args.force, state_dir=state_dir,
                )
        else:
            state = STATE_MISSING if ssh_repo_state == STATE_MISSING else STATE_CONFLICT
            if state == STATE_MISSING:
                detail = ("authoritative repository is missing; обычный apply клонирует его и затем установит "
                          "управляемый skill автоматически")
            else:
                detail = ("authoritative repository is not usable; исправьте конфликт repository, указанный выше, "
                          "затем повторите setup")
            reporter.add("skill ssh-relay", state, detail)

        if safe_usable:
            for skill_name, relative in safe_spec["skills"].items():
                source = safe_repo / relative
                valid, detail = validate_skill(source, skill_name)
                component = f"skill {skill_name}"
                if not valid:
                    reporter.add(component, STATE_CONFLICT, f"source invalid: {detail}")
                    continue
                if args.check and safe_repo_state == STATE_OUTDATED:
                    reporter.add(
                        component,
                        STATE_OUTDATED,
                        "dependency repository has upstream changes; обычный apply сначала выполнит безопасный ff-only "
                        "update репозитория, затем обновит управляемый skill автоматически",
                    )
                    continue
                manifest_changed |= reconcile_file(
                    component=component, destination=skills_dir / skill_name / "SKILL.md",
                    source_data=source.read_bytes(), source_label=f"agent-safe:{relative}",
                    manifest=manifest, reporter=reporter, check=args.check, force=args.force, state_dir=state_dir,
                )
        else:
            state = STATE_MISSING if safe_repo_state == STATE_MISSING else STATE_CONFLICT
            if state == STATE_MISSING:
                detail = ("authoritative repository is missing; обычный apply клонирует его и затем установит "
                          "управляемый skill автоматически")
            else:
                detail = ("authoritative repository is not usable; исправьте конфликт repository, указанный выше, "
                          "затем повторите setup")
            for skill_name in safe_spec["skills"]:
                reporter.add(f"skill {skill_name}", state, detail)

    if not args.check and manifest_changed:
        existed_before = manifest_path.exists()
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            current, error, pending = load_manifest(manifest_path)
            record = manifest["managed_files"].get("OpenCode config")
            if error or current != initial_manifest or pending != manifest_migration_pending:
                raise OSError("manifest changed during apply")
            if record != previous_config and record["sha256"] != sha256_bytes(config_path.read_bytes()):
                raise OSError("OpenCode config changed before manifest publication")
            save_manifest(manifest_path, manifest)
        except OSError as exc:
            reporter.add("ownership manifest", STATE_FAILED,
                         f"не удалось сохранить ownership manifest {manifest_path}: {exc}")
        else:
            action = "обновлён" if existed_before else "создан"
            reporter.add("ownership manifest", STATE_CONFIGURED, f"{action}: {manifest_path}")
    elif manifest_path.exists():
        reporter.add("ownership manifest", STATE_OK, str(manifest_path))
    else:
        reporter.add(
            "ownership manifest",
            STATE_MISSING,
            f"{manifest_path}; обычный apply создаст ownership manifest автоматически после успешного reconciliation",
        )

    reporter.render()
    return 2 if reporter.has_conflict else 0


if __name__ == "__main__":
    raise SystemExit(main())
