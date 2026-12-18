"""Runtime/package checks for opencode_setup."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from setup_external_updates import _version, _version_key
from setup_inventory import (
    active_instance,
    duplicate_recommendation,
    executable_inventory,
    isolated_manager_detail,
    render_instances,
    report_common_tool_inventory,
)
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
    public_bin_dir,
    run,
)


def ensure_ssh_relay_runtime(repo: Path, python_exe: str, reporter: Reporter,
                             check: bool, skip_install: bool) -> None:
    if sys.version_info < (3, 12):
        reporter.add("ssh_relay runtime", STATE_CONFLICT, "для ssh_relay требуется Python 3.12+")
        return
    if skip_install:
        reporter.add("ssh_relay runtime", STATE_SKIPPED, "установка/проверка зависимостей пропущена")
        return
    import_test = run([python_exe, "-c", "import paramiko"])
    installed_now = False
    if import_test.returncode != 0:
        if check:
            reporter.add(
                "ssh_relay runtime",
                STATE_MISSING,
                "отсутствует Python-зависимость paramiko; обычный apply установит её автоматически "
                "в управляемый Python runtime",
            )
            return
        install = run([python_exe, "-m", "pip", "install", "paramiko"])
        if install.returncode != 0:
            reporter.add(
                "ssh_relay runtime",
                STATE_FAILED,
                "не удалось установить paramiko в управляемый Python runtime: " + install.stderr.strip()[-400:],
            )
            return
        installed_now = True
    version = run([python_exe, str(repo / "ssh_relay.py"), "--version"])
    help_cp = run([python_exe, str(repo / "ssh_relay.py"), "--help"])
    if version.returncode != 0 or help_cp.returncode != 0 or "job" not in help_cp.stdout:
        state = STATE_FAILED if installed_now else STATE_CONFLICT
        detail = ("paramiko установлен, но итоговая проверка ssh_relay не пройдена: "
                  "--version/--help завершились ошибкой либо отсутствует команда job")
        reporter.add("ssh_relay runtime", state, detail)
    else:
        detail = version.stdout.strip() or "проверено"
        if installed_now:
            reporter.add("ssh_relay runtime", STATE_CONFIGURED,
                         "paramiko установлен в управляемый Python runtime; итоговая проверка: " + detail)
        else:
            reporter.add("ssh_relay runtime", STATE_OK, detail)


def _module_origin(python_exe: str, module: str) -> Path | None:
    code = ("import pathlib, " + module + "; "
            + "print(pathlib.Path(" + module + ".__file__).resolve())")
    cp = run([python_exe, "-c", code])
    if cp.returncode != 0 or not cp.stdout.strip():
        return None
    try:
        return Path(cp.stdout.strip()).resolve()
    except OSError:
        return None


def ensure_agent_safe_runtime(repo: Path, python_exe: str, reporter: Reporter,
                              check: bool, skip_install: bool) -> None:
    if skip_install:
        reporter.add("agent-safe runtime", STATE_SKIPPED, "установка/проверка зависимостей пропущена")
        return

    repo_resolved = repo.resolve()
    origin = _module_origin(python_exe, "agent_safe")
    managed_import = origin is not None and origin.is_relative_to(repo_resolved)
    installed_now = False
    if not managed_import:
        state = STATE_MISSING if origin is None else STATE_OUTDATED
        detail = ("editable-пакет не установлен" if origin is None
                  else f"импорт разрешается вне управляемого репозитория: {origin}")
        if check:
            reporter.add(
                "agent-safe runtime",
                state,
                detail + "; обычный apply установит управляемый editable-пакет автоматически",
            )
            return
        install = run([python_exe, "-m", "pip", "install", "-e", str(repo)])
        if install.returncode != 0:
            reporter.add(
                "agent-safe runtime",
                STATE_FAILED,
                "не удалось выполнить управляемую editable-установку: " + install.stderr.strip()[-400:],
            )
            return
        installed_now = True
        origin = _module_origin(python_exe, "agent_safe")
        if origin is None or not origin.is_relative_to(repo_resolved):
            reporter.add(
                "agent-safe runtime",
                STATE_FAILED,
                "editable install выполнен, но итоговый import идёт не из управляемого репозитория",
            )
            return

    help_cp = run([python_exe, "-m", "agent_safe", "--help"])
    if help_cp.returncode != 0:
        reporter.add(
            "agent-safe runtime",
            STATE_FAILED if installed_now else STATE_CONFLICT,
            "python -m agent_safe --help завершился ошибкой",
        )
    elif installed_now:
        reporter.add("agent-safe runtime", STATE_CONFIGURED,
                     "управляемый editable-пакет установлен; import/help проверены")
    else:
        reporter.add("agent-safe runtime", STATE_OK, "управляемый editable import/help проверен")


def installed_version(package_json: Path) -> str | None:
    try:
        value = json.loads(package_json.read_text(encoding="utf-8")).get("version")
        return value if isinstance(value, str) else None
    except Exception:
        return None


def _npm_global_version(npm: str, package: str) -> str | None:
    cp = run([npm, "list", "-g", "--depth=0", "--json", package])
    if not cp.stdout.strip():
        return None
    try:
        data = json.loads(cp.stdout)
        value = data.get("dependencies", {}).get(package, {}).get("version")
        return value if isinstance(value, str) else None
    except (json.JSONDecodeError, AttributeError):
        return None


def _npm_latest_version(npm: str, package: str) -> str | None:
    cp = run([npm, "view", package, "version", "--json"])
    if cp.returncode != 0 or not cp.stdout.strip():
        return None
    try:
        value = json.loads(cp.stdout)
        return value if isinstance(value, str) and value else None
    except json.JSONDecodeError:
        return None


def _resolve_npm_target(npm: str, package: str, configured: object, *, installed_version: str | None = None) -> str | None:
    policy = str(configured or "latest").strip()
    if policy == "match-opencode" and installed_version:
        return installed_version if _npm_latest_version(npm, f"{package}@{installed_version}") == installed_version else None
    if policy.lower() == "latest":
        return _npm_latest_version(npm, package)
    return policy


def _choco_installed_version() -> str | None:
    choco = shutil.which("choco")
    if not choco:
        return None
    commands = [
        [choco, "list", "--limit-output", "--exact", "opencode"],
        [choco, "list", "--local-only", "--limit-output", "--exact", "opencode"],
    ]
    for cmd in commands:
        cp = run(cmd)
        if cp.returncode != 0:
            continue
        for line in cp.stdout.splitlines():
            if line.lower().startswith("opencode|"):
                return line.split("|", 1)[1].strip() or None
    return None


def _scoop_installed_version() -> str | None:
    scoop = shutil.which("scoop")
    if not scoop:
        return None
    cp = run([scoop, "list", "opencode"])
    if cp.returncode != 0:
        return None
    for line in cp.stdout.splitlines():
        match = re.search(r"\bopencode\s+([0-9][^\s]*)", line, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _brew_installed_version() -> str | None:
    brew = shutil.which("brew")
    if not brew:
        return None
    for formula in ("anomalyco/tap/opencode", "opencode"):
        cp = run([brew, "list", "--versions", formula])
        if cp.returncode != 0 or not cp.stdout.strip():
            continue
        parts = cp.stdout.strip().split()
        if len(parts) >= 2:
            return parts[-1]
    return None


def _known_opencode_managers(npm: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if npm:
        npm_version = _npm_global_version(npm, "@opencode/cli") or _npm_global_version(npm, "opencode-ai")
        if npm_version:
            result["npm"] = npm_version
    choco_version = _choco_installed_version()
    if choco_version:
        result["choco"] = choco_version
    scoop_version = _scoop_installed_version()
    if scoop_version:
        result["scoop"] = scoop_version
    brew_version = _brew_installed_version()
    if brew_version:
        result["brew"] = brew_version
    return result


def _update_command(manager: str, cli_package: str = "opencode-ai") -> str | None:
    if cli_package == "@opencode/cli":
        return None
    return {
        "curl": "opencode upgrade --method curl",
        "npm": f"npm install -g {cli_package}@latest",
        "pnpm": f"pnpm install -g {cli_package}@latest",
        "bun": f"bun install -g {cli_package}@latest",
        "choco": "choco upgrade opencode -y",
        "scoop": "scoop update opencode",
        "brew": "brew upgrade anomalyco/tap/opencode",
    }.get(manager)


def _uninstall_command(manager: str) -> str | None:
    return {
        "npm": "npm uninstall -g opencode-ai",
        "pnpm": "pnpm remove -g opencode-ai",
        "bun": "bun remove -g opencode-ai",
        "choco": "choco uninstall opencode -y",
        "scoop": "scoop uninstall opencode",
        "brew": "brew uninstall anomalyco/tap/opencode",
    }.get(manager)


def _version_number(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b", text)
    return match.group(1) if match else None


def _npm_public_bin_collision(npm: str) -> str | None:
    """Do not let npm overwrite an already published public command."""
    public = public_bin_dir() / ("opencode.cmd" if os.name == "nt" else "opencode")
    if not (public.exists() or public.is_symlink()):
        return None
    cp = run([npm, "prefix", "-g"])
    if cp.returncode != 0 or not cp.stdout.strip():
        return f"не удалось проверить npm global prefix при существующем {public}; установка остановлена"
    prefix = Path(cp.stdout.strip()).expanduser().resolve()
    npm_bin = prefix if os.name == "nt" else prefix / "bin"
    if npm_bin.resolve() != public.parent.resolve():
        return None
    return (
        f"npm global prefix публикует opencode в {public}, где уже есть команда; "
        "npm install может перезаписать управляемый shim. "
        "Укажите отдельный npm global prefix и повторите apply; существующий файл не изменён"
    )


def _reconcile_opencode_cli(config: dict[str, Any], reporter: Reporter, check: bool, npm: str | None) -> str | None:
    """Return a proven off-PATH version for the plugin's match-opencode policy."""
    cli_package = str(config["dependencies"].get("opencode-cli-package", "opencode-ai"))
    if cli_package not in {"opencode-ai", "@opencode/cli"}:
        reporter.add("OpenCode CLI", STATE_CONFLICT, f"unsupported OpenCode package: {cli_package}")
        return
    items = executable_inventory("opencode")
    active = active_instance(items)
    managers = _known_opencode_managers(npm)

    if len(items) > 1:
        details = render_instances(items)
        recommendation = duplicate_recommendation("OpenCode", items)
        uninstall_hints = []
        if active is not None:
            for item in items:
                if item.active or item.manager == "unknown":
                    continue
                command = _uninstall_command(item.manager)
                if command:
                    uninstall_hints.append(f"для {item.manager}: {command}")
        if uninstall_hints:
            recommendation += " Варианты удаления затенённых установок: " + "; ".join(uninstall_hints) + "."
        reporter.add(
            "OpenCode: дублирующиеся установки",
            STATE_CONFLICT,
            details + ". " + recommendation + " Автоматическая установка/обновление CLI остановлена.",
        )
        return

    if active is not None:
        actual_version = _version_number(active.version)
        if actual_version and (actual_version.startswith("2.") != (cli_package == "@opencode/cli")):
            reporter.add(
                "OpenCode CLI", STATE_CONFLICT,
                f"активный OpenCode {actual_version} не соответствует политике {cli_package}; "
                "проверьте конфигурацию V2 перед toolchainctl apply; CLI не изменён",
            )
            return
        if npm and active.manager == "npm":
            other_package = "opencode-ai" if cli_package == "@opencode/cli" else "@opencode/cli"
            if _npm_global_version(npm, other_package):
                reporter.add(
                    "OpenCode CLI", STATE_CONFLICT,
                    f"обнаружены оба npm-пакета OpenCode ({cli_package} и {other_package}); "
                    "автоматическое обновление остановлено до устранения неоднозначности",
                )
                return

    if cli_package == "@opencode/cli" and npm and not (set(managers) - {"npm"}):
        from setup_opencode_npm_fresh import pending_for_candidate, reconcile_cli
        if active is None or pending_for_candidate(active.path):
            return reconcile_cli(npm, reporter, check=check, registered=managers.get("npm"), runner=run,
                                 active=active.path if active else None, latest=lambda: _npm_latest_version(npm, cli_package))

    if active is None:
        if managers:
            detail = "; ".join(f"{name}={version}" for name, version in sorted(managers.items()))
            reporter.add(
                "OpenCode CLI",
                STATE_CONFLICT,
                "OpenCode зарегистрирован менеджером, но команда отсутствует в PATH: " + detail
                + ". Исправьте PATH или изолируйте/удалите неиспользуемую установку; setup не создаёт ещё одну копию.",
            )
            return
        if npm is None:
            reporter.add(
                "OpenCode CLI",
                STATE_MISSING,
                "OpenCode не найден; npm недоступен для текущего fresh-install пути. "
                "MANUAL ACTION REQUIRED: установите npm, доступный в PATH, затем повторите setup, "
                "либо предварительно установите OpenCode поддерживаемым standalone-способом.",
            )
            return
        latest_cli = _npm_latest_version(npm, cli_package)
        if latest_cli is None:
            reporter.add("OpenCode CLI", STATE_CONFLICT, f"не удалось получить актуальную версию npm-пакета {cli_package}")
            return
        collision = _npm_public_bin_collision(npm)
        if collision:
            reporter.add("OpenCode CLI", STATE_CONFLICT, collision)
            return
        if check:
            reporter.add(
                "OpenCode CLI",
                STATE_MISSING,
                f"OpenCode не найден; обычный apply установит автоматически через npm: {cli_package}@{latest_cli}",
            )
            return
        cp = run([npm, "install", "-g", f"{cli_package}@{latest_cli}"])
        if cp.returncode != 0:
            reporter.add("OpenCode CLI", STATE_FAILED,
                          "npm install не выполнил установку OpenCode: " + cp.stderr.strip()[-400:])
            return
        after = active_instance(executable_inventory("opencode"))
        after_version = _version_number(after.version) if after else None
        if after is None or after_version != latest_cli:
            reporter.add(
                "OpenCode CLI",
                STATE_FAILED,
                "npm install завершён, но итоговая проверка не нашла активный opencode целевой версии",
            )
            return
        reporter.add(
            "OpenCode CLI",
            STATE_CONFIGURED,
            f"OpenCode установлен через npm: {after.path}; {cli_package}@{latest_cli}",
        )
        return

    manager = active.manager
    if manager == "unknown":
        normalized_path = str(active.path).replace("\\", "/").lower()
        if "/.opencode/bin/opencode" in normalized_path or "/.local/bin/opencode" in normalized_path:
            manager = "curl"
        elif len(managers) == 1:
            manager = next(iter(managers))

    extra_managers = {name: version for name, version in managers.items() if name != manager}
    if extra_managers:
        detail = "; ".join(isolated_manager_detail(name, version) for name, version in sorted(extra_managers.items()))
        reporter.add("ПРЕДУПРЕЖДЕНИЕ: изолированные установки OpenCode", STATE_INFO, detail)

    update_command = _update_command(manager, cli_package)
    command_detail = f"; команда обновления: {update_command}" if update_command else "; команда обновления не определена"

    actual_version = _version_number(active.version)
    manager_version = managers.get(manager)
    if manager_version and actual_version and manager_version != actual_version:
        reporter.add(
            "ПРЕДУПРЕЖДЕНИЕ: версия OpenCode расходится с менеджером",
            STATE_INFO,
            f"активный executable сообщает {actual_version}, {manager} зарегистрировал {manager_version}. "
            "Возможны ручное/self-update изменение binary, stale shim или смешанная ownership; ничего не исправлено автоматически.",
        )

    if manager != "npm":
        reporter.add(
            "OpenCode CLI",
            STATE_OK,
            f"активный экземпляр: {active.path}; версия: {actual_version or active.version or 'не определена'}; "
            f"владелец: {manager}; npm-дубликат не создаётся{command_detail}",
        )
        return

    if npm is None:
        reporter.add(
            "OpenCode CLI",
            STATE_CONFLICT,
            "активный экземпляр классифицирован как npm, но команда npm недоступна; состояние не изменено",
        )
        return

    current_cli = _npm_global_version(npm, cli_package)
    if current_cli is None:
        reporter.add(
            "OpenCode CLI", STATE_CONFLICT,
            f"активный npm-экземпляр {active.path}, но npm не подтвердил установленный пакет {cli_package}; "
            "CLI не изменён; проверьте владельца установки и npm global prefix",
        )
        return
    latest_cli = _npm_latest_version(npm, cli_package)
    current_parsed = _version(current_cli)
    latest_parsed = _version(latest_cli)
    if latest_cli is None:
        reporter.add("OpenCode CLI", STATE_CONFLICT, f"не удалось получить актуальную версию npm-пакета {cli_package}")
    elif actual_version != current_cli:
        reporter.add(
            "OpenCode CLI", STATE_INFO,
            f"активный npm-экземпляр {active.path}; executable сообщает {actual_version or 'не определено'}, "
            f"npm зарегистрировал {current_cli}, npm latest {latest_cli}; "
            "версии активного CLI и npm расходятся; команда обновления не рекомендована",
        )
    elif current_parsed is None or latest_parsed is None:
        reporter.add(
            "OpenCode CLI", STATE_INFO,
            f"активный npm-экземпляр {active.path}; установлено {current_cli}; npm latest {latest_cli}; "
            "сравнить версии не удалось; команда обновления не рекомендована",
        )
    elif _version_key(latest_parsed) <= _version_key(current_parsed):
        if latest_cli != current_cli:
            reporter.add(
                "OpenCode CLI", STATE_INFO,
                f"активный npm-экземпляр {active.path}; установлено {current_cli}; npm latest {latest_cli} "
                "не новее установленной версии; команда обновления не рекомендована",
            )
            return
        reporter.add("OpenCode CLI", STATE_OK,
                     f"активный npm-экземпляр {active.path}; {cli_package}@{current_cli}; "
                     "доступных обновлений через npm не найдено")
    elif cli_package == "@opencode/cli":
        reporter.add(
            "OpenCode CLI", STATE_INFO,
            f"активный npm-экземпляр {active.path}. Установлено {current_cli}, доступно {latest_cli}. "
            "Обновление необязательно. Перед сменой версии проверьте совместимость с защитой запуска и профилем проекта.",
        )
    else:
        reporter.add(
            "OpenCode CLI", STATE_OUTDATED,
            f"активный npm-экземпляр {active.path}; установлено {current_cli}; доступно {latest_cli}; "
            f"executable сообщает {actual_version or 'не определено'}; "
            f"рекомендуемая команда обновления: `{update_command}`; "
            "обычный apply не обновляет уже установленный OpenCode",
        )


def reconcile_npm(config_dir: Path, config: dict[str, Any], reporter: Reporter,
                  check: bool, skip: bool) -> None:
    report_common_tool_inventory(reporter)
    if skip:
        reporter.add("OpenCode npm packages", STATE_SKIPPED, "установка/проверка npm-пакетов пропущена")
        return
    npm = shutil.which("npm")

    off_path_version = _reconcile_opencode_cli(config, reporter, check, npm)

    if any(item.component == "OpenCode CLI" and item.state in {STATE_CONFLICT, STATE_FAILED}
           for item in reporter.results):
        reporter.add("OpenCode plugin", STATE_CONFLICT, "проверка CLI не пройдена; установка плагина остановлена")
        return

    if not npm:
        if active_instance(executable_inventory("opencode")) is not None:
            reporter.add(
                "OpenCode npm packages",
                STATE_OK,
                "npm недоступен и не требуется для уже установленного OpenCode; "
                "@opencode-ai/plugin при необходимости устанавливается самим OpenCode через Bun при загрузке config",
            )
        else:
            reporter.add(
                "OpenCode npm packages",
                STATE_CONFLICT,
                "npm недоступен для текущего fresh-install пути OpenCode; MANUAL ACTION REQUIRED: "
                "установите npm либо предварительно установите OpenCode поддерживаемым standalone-способом",
            )
        return

    plugin_package = "@opencode/plugin" if config["dependencies"].get("opencode-cli-package") == "@opencode/cli" else "@opencode-ai/plugin"
    configured = config["dependencies"].get(plugin_package, "latest")
    if str(configured).lower() == "match-opencode" and any(
            item.component == "OpenCode CLI" and item.state == STATE_MISSING for item in reporter.results):
        reporter.add("OpenCode plugin", STATE_MISSING, "версия плагина будет определена после установки CLI")
        return
    target = (_resolve_npm_target(npm, plugin_package, configured, installed_version=off_path_version)
              if off_path_version and str(configured).lower() == "match-opencode"
              else _resolve_npm_target(npm, plugin_package, configured))
    if target is None:
        reporter.add("OpenCode plugin", STATE_CONFLICT,
                     f"не удалось определить целевую версию {plugin_package} для политики {configured!r}")
        return

    package_json = config_dir / "node_modules" / plugin_package / "package.json"
    current = installed_version(package_json)
    if current == target:
        suffix = " (npm latest)" if str(configured).lower() == "latest" else ""
        reporter.add("OpenCode plugin", STATE_OK, target + suffix)
        return
    state = STATE_MISSING if current is None else STATE_OUTDATED
    if check:
        reporter.add(
            "OpenCode plugin",
            state,
            f"цель {target}, установлено {current or 'нет'}; обычный apply установит/обновит plugin автоматически",
        )
        return

    config_dir.mkdir(parents=True, exist_ok=True)
    cp = run([npm, "install", "--prefix", str(config_dir), "--save-exact", f"{plugin_package}@{target}"])
    if cp.returncode != 0:
        reporter.add("OpenCode plugin", STATE_FAILED,
                     "npm install не выполнил установку/обновление plugin: " + cp.stderr.strip()[-400:])
    elif installed_version(package_json) != target:
        reporter.add("OpenCode plugin", STATE_FAILED,
                     "npm install завершён, но итоговая проверка не видит целевую версию plugin")
    else:
        action = "установлен" if current is None else f"обновлён с {current}"
        reporter.add("OpenCode plugin", STATE_CONFIGURED, f"{action} до {target} через npm")
