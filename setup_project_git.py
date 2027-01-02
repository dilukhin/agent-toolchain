"""Предварительная проверка Git. Не включает профиль, не выдаёт доверие, не вызывает status."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

import bootstrap_core
import project_profile_launch as profile
import proxy_tools
from setup_inventory import guarded_opencode_target
from setup_project_preview import decisions, layers, server
from setup_workspace_trust import WorkspaceTrustProvider, _outside_workspace, _plain_stat, observe_workspace
from toolchain_state import canonical_state_dir

CORE = Path(__file__).resolve().parent
# Совместимая пара из opencode_permissions ef51e695 и agent-toolchain ab3c9e02.
PINS = {
    "templates/git-status-v2/profile.js": "38f78817d0a050c9aa1b5026a0e600af0ef3d3eff6dbb37de38159e186fc070c",
    "templates/git-status-v2/entry.js": "56fde69c821199902e454dc21153ab46374b7cb9eb7a62299ed08070f9916e9d",
    "project_git_status.py": "1bda355050ac59eb947a3895b992f2dfdd2782252a684c8b50f961a16ff168a7",
}
COMMANDS = {"short": "git status --short", "branch": "git status --short --branch"}
EFFECT = {"allow": "разрешено", "deny": "запрещено", "ask": "запрос", "unavailable": "недоступно"}


def require(ok):
    if not ok:
        raise ValueError("Условия проверки Git не подтверждены")


def installed(root):
    require(not CORE.is_relative_to(root) and not Path(sys.executable).resolve().is_relative_to(root))
    _plain_stat(CORE / bootstrap_core.CORE_MARKER)
    marker = bootstrap_core._owned_core(CORE)
    require(marker and marker.get("payload") and marker["fingerprint"] == bootstrap_core.source_fingerprint(CORE))
    for name, digest in PINS.items():
        path = CORE / name
        require(_plain_stat(path).st_size <= 65536 and path.resolve(strict=True) == path
                and hashlib.sha256(path.read_bytes()).hexdigest() == digest)
    return marker["fingerprint"]


def conditions(root):
    fingerprint = installed(root)
    observed = observe_workspace(str(root))
    _outside_workspace(canonical_state_dir(), observed)
    _plain_stat(root / ".git", directory=True)
    enabled = profile.active(root)
    fact = WorkspaceTrustProvider().lookup(observed)
    if not fact or "git_read" not in fact["scopes"]:
        return fingerprint, observed, enabled, None
    # Только при действующем доверии читаем метаданные. Содержимое не включаем в отчёт.
    import project_git_status as reader
    spec = reader.prepare(root)
    require(spec["binding"]["workspace"] == observed and spec["digest"] == PINS["project_git_status.py"])
    reader.snapshot(root)
    return fingerprint, observed, enabled, spec


def permissions(api, root, *, commands=COMMANDS, tool="git_status"):
    stamp = layers(api, False)
    session = api("/api/session", {"agent": "build", "title": "Проверка разрешений Git",
                                   "location": {"directory": str(root)}})["data"]["id"]
    require(re.fullmatch(r"ses_[a-zA-Z0-9_-]+", session))
    route = f"/api/session/{session}"
    rows = {}
    try:
        for mode, command in commands.items():
            row = rows[mode] = {}
            checks = [(tool, mode), ("shell", command)]
            if tool == "git_revision" and mode in COMMANDS:
                # Обе формы статуса проверяем как прямые вызовы оболочки.
                checks = [("shell", command)]
            for action, resource in checks:
                reply = api(route + "/permission", {"action": action, "resources": [resource],
                                                     "agent": "build", "save": []})["data"]
                effect = reply["effect"]
                require(effect in ("allow", "ask", "deny"))
                if effect == "ask":
                    req = reply["id"]
                    require(re.fullmatch(r"per_[a-zA-Z0-9_-]+", req))
                    pending = api(route + "/permission")["data"]
                    require(len(pending) == 1 and pending[0]["id"] == req
                            and pending[0]["action"] == action and pending[0]["resources"] == [resource])
                    api(f"{route}/permission/{req}/reply", {"decision": "reject"})
                require(not api(route + "/permission")["data"])
                row[action] = effect
        require(layers(api, False) == stamp)
        return rows, stamp
    finally:
        api(route, method="DELETE")


def paired_effect(original, candidate, tool):
    for pair in (original, candidate):
        require(set(pair) == {tool, "shell"} and
                all(item in ("allow", "ask", "deny") for item in pair.values()))
    # Запрет сильнее вопроса. Исчезновение вопроса после смены правил не даёт разрешения.
    both = [*original.values(), *candidate.values()]
    return ("deny" if "deny" in both else "ask" if "ask" in both else "allow")


def forecast(enabled, trusted, before, limited):
    result = {"schema": 1, "mode": "git-preview", "version": "2.4.6", "agent": "build",
              "profile_enabled": enabled, "git_read_confirmed": trusted, "tool_enabled": False,
              "ui_prompts": None, "cases": {}}
    for mode in COMMANDS:
        original, candidate = before[mode], limited[mode]
        decision = paired_effect(original, candidate, "git_status")
        result["cases"][mode] = {"original": original, "limited": candidate,
                                 "permissions": decision, "with_current_trust": decision if trusted else "unavailable"}
    return result


def command_paths(root, command):
    # В Windows для установки через npm возможны два пути — Node.js и сам сценарий.
    require(len(command) in (1, 2))
    for arg in command:
        path = Path(arg)
        require(path.is_absolute() and not path.resolve(strict=True).is_relative_to(root))


STATUS_KEYS = {"git_status": "short", "branch_status": "branch"}


def sample_file(root, filename):
    path = Path(filename)
    require(path.parts and not path.anchor and ".." not in path.parts
            and path.name.lower() not in ("workspace-trust.json", "workspace-trust.json.lock")
            and all(part.isprintable() and not part.endswith((" ", ".")) and ":" not in part
                    and "\\" not in part for part in path.parts))
    current = root
    for part in path.parts[:-1]:
        current /= part
        _plain_stat(current, directory=True)
    target = root / path
    info = _plain_stat(target)
    require(target.resolve(strict=True) == target)
    return path.as_posix(), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def transition(git, baseline, ordinary, limited):
    """Сравнение примеров. Этот отчёт не используется как разрешение на запуск."""
    from setup_project_profile import LABELS

    effects = {"allow", "ask", "deny", "unknown"}
    for rows in (baseline, ordinary, limited):
        require(set(rows) == set(LABELS) and set(rows.values()) <= effects)
    current = ordinary if git["profile_enabled"] else baseline
    proposed = dict(limited)
    direct = {}
    for key, mode in STATUS_KEYS.items():
        check = git["cases"][mode]
        require(baseline[key] == check["original"]["shell"])
        # У прямой команды в испытательном профиле нет исключения инструмента.
        direct[mode] = "deny" if check["limited"]["shell"] == "deny" else "ask"
        proposed[key] = check["permissions"]
    for key in LABELS:
        if "deny" in (baseline[key], current[key]):
            require(proposed[key] == "deny")
    require(proposed["protected"] == proposed["destructive"] == "deny"
            and all(proposed[k] != "allow" for k in ("outside", "compound")))
    cases = {k: {"current": current[k], "proposed": proposed[k]} for k in LABELS}
    return {
        "schema": 1, "mode": "git-plan", "version": git["version"], "agent": git["agent"],
        "profile_enabled": git["profile_enabled"], "tool_enabled": False,
        "git_read_confirmed": git["git_read_confirmed"], "ui_prompts": None,
        "cases": cases, "git_checks": git["cases"], "direct_shell": direct,
        "extra_asks": [k for k in LABELS if current[k] == "allow" and proposed[k] == "ask"],
        "new_allows": [k for k in LABELS if current[k] == "ask" and proposed[k] == "allow"],
        "restored_allows": [k for k in LABELS if current[k] == "allow" and proposed[k] in ("ask", "deny")],
        "unknown_cases": [k for k in LABELS if "unknown" in (current[k], proposed[k])],
        "two_checks_ask": [mode for mode, row in git["cases"].items()
                           if set(row["limited"].values()) == {"ask"}],
    }


RULE_LABELS = {
    "tool_rule": "Есть отдельное правило git_status. Не заменяйте его общим согласием.",
    "general_candidate": "Оба запроса согласуются с общим правилом. Отдельных правил git_status не обнаружено.",
    "different_decisions": "Решения отличаются от случая с двумя запросами и разрешённой оболочкой.",
    "unknown": "Не удалось однозначно определить вид правил.",
}


def rule_shape(rules, original, limited):
    """Только признак для диагностики. Не вычисляет разрешение и не возвращает исходные строки."""
    if not isinstance(rules, list):
        return "unknown"
    fallback = specific = False
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) != {"action", "resource", "effect"}
                or not isinstance(rule["action"], str) or not isinstance(rule["resource"], str)
                or not rule["resource"] or rule["effect"] not in ("allow", "ask", "deny")):
            return "unknown"
        action = rule["action"]
        if action == "*":
            if rule["resource"] != "*" or rule["effect"] == "deny":
                return "unknown"
            fallback = rule["effect"] == "ask"
        elif not re.fullmatch(r"[a-zA-Z0-9_.-]+", action):
            return "unknown"
        elif action.lower() == "git_status":
            specific = True
    if specific:
        return "tool_rule"
    expected = {mode: {"shell": "allow", "git_status": "ask"} for mode in COMMANDS}
    if original != expected or limited != expected:
        return "different_decisions"
    return "general_candidate" if fallback else "unknown"


def checked_rules(api, stamp):
    # Сверяем именно те правила и сохранённые решения, по которым получен прогноз.
    agents = api("/api/agent")["data"]
    matches = [a["permissions"] for a in agents if a["id"] == "build"]
    require(len(matches) == 1)
    rules = matches[0]
    saved = api("/api/permission/saved")["data"]
    require(hashlib.sha256(json.dumps([rules, saved], sort_keys=True).encode()).hexdigest() == stamp)
    return rules


def probe_command(root, env):
    _, command = guarded_opencode_target()
    return command, probe_version(root, env, command)


def probe_version(root, env, command):
    require(sys.platform in ("win32", "linux") and platform.machine().lower() in ("amd64", "x86_64"))
    require(not env.get("OPENCODE_CONFIG_CONTENT"))
    command_paths(root, command)
    version = subprocess.run([*command, "--version"], env=env, cwd=root, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    require(profile.version_number(version) == "2.4.6")
    return version


def revision_commands(repository, commit):
    # Ровно две строки для API разрешений. Никогда не передаются в оболочку.
    require(isinstance(repository, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}", repository)
            and not repository.endswith(".")
            and not re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])", repository.split(".")[0]))
    require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit))
    directory = (".\\" if sys.platform == "win32" else "./") + repository
    return {
        "verify": f"git --no-optional-locks --no-lazy-fetch -C {directory} rev-parse --verify '{commit}^{{commit}}'",
        "refs": f"git --no-optional-locks -C {directory} rev-parse HEAD origin/main",
    }


def revision_environment(env):
    # Не очищаем окружение только у диагностики. В этом случае сравнивались
    # бы разные условия запуска. Проверяем также различный регистр в Windows.
    overrides = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE", "GIT_NAMESPACE",
                 "GIT_QUARANTINE_PATH", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE",
                 "GIT_GRAFT_FILE", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
                 "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"}
    require(not overrides.intersection(key.upper() for key in env))
    for key, value in env.items():
        if key.upper() in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            require(value == os.devnull)


def revision_layout(meta):
    """Только основные признаки обычной копии. Не разбираем историю и конфигурацию."""
    def identity(path, directory=True):
        info = _plain_stat(path, directory=directory)
        require(info.st_ino and path.resolve(strict=True) == path)
        if not directory:
            require(0 < info.st_size <= 512)
        return info.st_dev, info.st_ino, info.st_size if not directory else None

    layout = (identity(meta), identity(meta / "objects"), identity(meta / "refs"),
              identity(meta / "HEAD", directory=False))
    try:
        identity(meta / "objects/info")
    except FileNotFoundError:
        pass
    for extra in ("commondir", "config.worktree", "objects/info/alternates",
                  "objects/info/http-alternates", "shallow", "modules", "refs/replace"):
        try:
            (meta / extra).lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Неподдерживаемая структура Git")
    return layout


def revision_launch(root):
    origin, command = guarded_opencode_target()
    command_paths(root, command)
    paths = (Path(origin), *map(Path, command))
    stamps = {}
    for path in dict.fromkeys(paths):
        require(path.is_absolute() and path.resolve(strict=True) == path and not path.is_relative_to(root))
        info = _plain_stat(path)
        require(info.st_ino)
        with path.open("rb") as stream:
            require(os.path.samestat(info, os.fstat(stream.fileno())))
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(os.path.samestat(info, _plain_stat(path)))
        stamps[path] = (info.st_dev, info.st_ino, digest)
    return command, tuple((str(path), stamps[path]) for path in paths)


def revision_conditions(parent, repository):
    revision_environment(os.environ)
    require(parent.is_absolute() and parent.resolve(strict=True) == parent)
    fingerprint = installed(parent)
    for folder in (parent, *parent.parents):
        try:
            (folder / ".git").lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Папка запуска уже находится в Git")
    _plain_stat(parent, directory=True)
    require(not profile.active(parent))
    session = observe_workspace(str(parent))
    _outside_workspace(canonical_state_dir(), session)
    target = parent / repository
    _plain_stat(target, directory=True)
    require(target.resolve(strict=True) == target)
    layout = revision_layout(target / ".git")
    child = observe_workspace(str(target))
    _outside_workspace(canonical_state_dir(), child)
    child_profile = profile.active(target)
    # Доверие читаем последним, после сверки ядра и обоих профилей.
    fact = WorkspaceTrustProvider().lookup(child)
    return {"core": fingerprint, "session": session, "child": child,
            "metadata": layout, "child_profile": child_profile,
            "trusted": bool(fact and "git_read" in fact["scopes"])}


def revision_case(before, after, *, trusted, supported):
    """Решения правил и возможные вопросы при разовых согласиях, без оценки окон."""
    combined = paired_effect(before, after, "git_revision")

    # Не ослабляем исходный запрет или явный запрос при расхождении проходов.
    def strict(action):
        pair = (before[action], after[action])
        return "deny" if "deny" in pair else "ask" if "ask" in pair else "allow"

    tool, shell = strict("git_revision"), strict("shell")
    asks = []
    if tool == "ask":
        asks.append("git_revision")
    if tool != "deny" and shell == "ask":
        asks.append("shell")
    direct = "deny" if shell == "deny" else "ask" if supported else "unknown"
    conditional = combined if supported or combined == "deny" else "unknown"
    return {"original": before, "limited": after, "permissions": combined,
            "with_current_trust": conditional if trusted else "unavailable",
            "first_ask": asks[0] if asks else None,
            "second_ask": asks[1] if len(asks) == 2 else None,
            "ask_before_deny": bool(asks and combined == "deny"),
            "extra_ask": len(asks) > int(before["shell"] == "ask"),
            "direct_shell": direct,
            "direct_extra_ask": (before["shell"] == "allow" and direct == "ask") if supported else None}


def exact_call_forecast(repository, cases, trusted):
    """Только условное сравнение с передачей точной строки инструменту из №91."""
    # Установщик не анализирует текст оболочки. Используются только два
    # ресурса revision_commands с тем же именем и тем же идентификатором.
    shape = bool(re.fullmatch("[a-z]{4,24}", repository))
    result = {"name_shape_matches": shape, "fixture_name_matches": repository == "sample",
              "enabled": False, "cases": {}}
    for mode, row in cases.items():
        effect = row["permissions"]
        if not shape:
            result["cases"][mode] = {"rule_result": "deny" if effect == "deny" else "unknown",
                                     "extra_ask": None, "keeps_original_allow_if_routed": None}
            continue
        # Согласие с исходной командой не заменяет проверку инструмента.
        allowed = row["original"]["shell"] == "allow"
        result["cases"][mode] = {
            "rule_result": effect, "extra_ask": row["extra_ask"],
            "keeps_original_allow_if_routed": (trusted and effect == "allow") if allowed else None,
        }
    return result


def status_controls(original, limited):
    controls = {}
    for mode in COMMANDS:
        before, after = original[mode]["shell"], limited[mode]["shell"]
        require(before in EFFECT and after in EFFECT and "unavailable" not in (before, after))
        controls[mode] = {"original": before, "limited": after,
                          "extra_ask": before == "allow" and after == "ask"}
    return controls


def revision_plan(workspace, repository, commit):
    commands = revision_commands(repository, commit)
    parent = workspace.absolute()
    queries = {**commands, **COMMANDS}
    initial = revision_conditions(parent, repository)
    with proxy_tools.project_probe_environment() as env:
        revision_environment(env)
        launch = revision_launch(parent)
        command = launch[0]
        probe_version(parent, env, command)

        def unchanged():
            revision_environment(env)
            require(revision_conditions(parent, repository) == initial and revision_launch(parent) == launch)

        unchanged()
        with server(command, parent, env) as api:
            original, stamp = permissions(api, parent, commands=queries, tool="git_revision")
        overlay = {"policies": [{"action": "experimental.permission.save", "resource": name, "effect": "deny"}
                                for name in ("git_revision:*", "shell:git --no-optional-locks *")]}
        unchanged()
        with server(command, parent, {**env, "OPENCODE_CONFIG_CONTENT": json.dumps(overlay)}) as api:
            limited, current = permissions(api, parent, commands=queries, tool="git_revision")
        require(current == stamp)
        revision_environment(env)
    # Отзыв возможен и при закрытии окружения, и при чтении файлов программы.
    require(revision_launch(parent) == launch)
    final = revision_conditions(parent, repository)
    require(final == initial)
    supported = repository == "repo"
    cases = {mode: revision_case(original[mode], limited[mode], trusted=final["trusted"],
                                 supported=supported) for mode in commands}
    return {"schema": 1, "mode": "revision-plan", "version": "2.4.6", "agent": "build",
            "parent_git": False, "parent_profile_enabled": False,
            "child_profile_enabled": final["child_profile"], "git_read_confirmed": final["trusted"],
            "tool_enabled": False, "ui_prompts": None, "cases": cases,
            "fixture_name_supported": supported, "save_verified": False,
            "exact_call": exact_call_forecast(repository, cases, final["trusted"]),
            "status_controls": status_controls(original, limited),
            "layout": "basic_only", "target_verified": False,
            "extra_asks": [m for m, row in cases.items() if row["extra_ask"]],
            "two_checks_ask": [m for m, row in cases.items() if row["second_ask"]],
            "direct_extra_asks": [m for m, row in cases.items() if row["direct_extra_ask"]]
            if supported else None}


def run_revision_plan(workspace, repository, commit, as_json):
    try:
        report = revision_plan(workspace, repository, commit)
    except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError,
            http.client.HTTPException, subprocess.SubprocessError):
        if as_json:
            print(json.dumps({"schema": 1, "mode": "revision-plan", "error": "unverified"}))
        else:
            print("Прогноз не подтверждён. Проверьте папку запуска вне Git, имя дочерней копии, "
                  "идентификатор коммита, прокси и установку OpenCode 2.4.6.", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
        return 0
    print("Новый запуск из папки без Git и без профиля. Профиль дочерней копии " +
          ("включён." if report["child_profile_enabled"] else "выключен."))
    print("Для дочерней копии git_read " +
          ("подтверждено." if report["git_read_confirmed"] else "не подтверждено. Инструмент недоступен."))
    if report["fixture_name_supported"]:
        print("Имя совпадает с repo из опыта №90 с прямым вызовом.")
    else:
        print("Для прямого вызова в опыте №90 проверено только имя repo. "
              "Порядок вопросов условный, решение профиля неизвестно.")
    print("Проверены только основные элементы Git. Пригодность копии для исполнения не подтверждена.")
    print("Ограничение сохранения Always отдельно не проверялось.")
    for mode, title in (("verify", "Проверка коммита"), ("refs", "Сверка HEAD и origin/main")):
        row = report["cases"][mode]
        print(f"{title}. Сейчас через оболочку — {EFFECT[row['original']['shell']]}. "
              f"При ограничении Always для инструмента — {EFFECT[row['limited']['git_revision']]}, "
              f"для самой команды — {EFFECT[row['limited']['shell']]}. "
              f"Общий прогноз по правилам — {EFFECT[row['permissions']]}. "
              f"Напрямую в испытательном профиле — {EFFECT.get(row['direct_shell'], 'неизвестно')}.")
        if row["first_ask"]:
            source = "инструмент" if row["first_ask"] == "git_revision" else "оболочка"
            print("Первый запрос — " + source + ".")
        if row["ask_before_deny"]:
            print("После разового согласия оболочка запретит операцию.")
        if row["second_ask"]:
            print("После разового согласия возможен второй запрос у оболочки.")
        if row["direct_extra_ask"]:
            print("Прямой вызов добавит запрос вместо прежнего разрешения.")
        if mode in report["extra_asks"]:
            print("Возможен дополнительный запрос.")
    for mode, row in report["status_controls"].items():
        print(f"{COMMANDS[mode]} в папке сеанса. Сейчас — {EFFECT[row['original']]}, "
              f"при ограничении Always — {EFFECT[row['limited']]}.")
        if row["extra_ask"]:
            print("Для статуса появится дополнительный запрос.")
    exact = report["exact_call"]
    if exact["name_shape_matches"]:
        print("Если точная строка передана инструменту, действуют обе проверки выше.")
        if exact["fixture_name_matches"]:
            print("Имя совпадает с sample из опыта №91 с передачей строки инструменту. "
                  "Для этой рабочей копии передача не проверена.")
        else:
            print("Совпадает только форма имени из опыта №91. Для этой папки передача не проверена.")
        for mode, row in exact["cases"].items():
            print(f"{mode} по правилам — {EFFECT[row['rule_result']]}.")
            if row["keeps_original_allow_if_routed"] is True:
                print("Условно сохраняется исходное разрешение при действующем доверии.")
            elif row["keeps_original_allow_if_routed"] is False:
                print("Сохранение прежнего разрешения не подтверждено.")
    else:
        print("Передача строки инструменту для такого имени не проверена.")
    print("Инструмент не подключён. Коммит и ссылки не проверялись. Число окон неизвестно.")
    return 0


def inspect(root, *, filename=None, check_source=False):
    require(not check_source or filename is not None)
    require(sys.platform in ("win32", "linux") and platform.machine().lower() in ("amd64", "x86_64"))
    initial = conditions(root)
    if filename is not None:
        sample = sample_file(root, filename)
    with proxy_tools.project_probe_environment() as env:
        command, version = probe_command(root, env)
        with server(command, root, env) as api:
            original, stamp = permissions(api, root)
            if check_source:
                rules = checked_rules(api, stamp)
            if filename is not None:
                baseline, same = decisions(api, root, sample[0], candidate=False)
                require(same == stamp)
        overlay = {"policies": [{"action": "experimental.permission.save", "resource": name, "effect": "deny"}
                                for name in ("git_status:*", "shell:git status*", "edit:*")]}
        with server(command, root, {**env, "OPENCODE_CONFIG_CONTENT": json.dumps(overlay)}) as api:
            limited, current = permissions(api, root)
        require(current == stamp)
        git = forecast(initial[2], initial[3] is not None, original, limited)
        if filename is None:
            require(conditions(root) == initial)
            return git
        # Для общих файловых правил используем штатную проверку без регистрации git_status.
        # Два решения оболочки заменяем оценкой отдельного инструмента в transition.
        ordinary_env = profile.configured_env(env, root, CORE / "templates/trusted-project-v2",
                                              version, preview=True)
        with server(command, root, ordinary_env) as api:
            ordinary, same = decisions(api, root, sample[0], candidate=True)
            require(same == stamp)
        config = json.loads(ordinary_env["OPENCODE_CONFIG_CONTENT"])
        plan_env = {**env, "OPENCODE_CONFIG_CONTENT": json.dumps({**config, **overlay})}
        with server(command, root, plan_env) as api:
            proposed, same = decisions(api, root, sample[0], candidate=True, check_save=True)
            require(same == stamp)
        require(conditions(root) == initial and sample_file(root, filename) == sample)
        report = transition(git, baseline, ordinary, proposed)
        if check_source:
            report["git_rule_shape"] = rule_shape(rules, original, limited)
        return report


def print_plan(report):
    from setup_project_profile import LABELS

    effects = {**EFFECT, "unknown": "неизвестно"}
    print("Текущий режим — " + ("проектный профиль." if report["profile_enabled"] else "без профиля."))
    print("Прогноз для отдельного запуска OpenCode 2.4.6 с профилем и ограничением Always.")
    if not report["git_read_confirmed"]:
        print("Доверие git_read не подтверждено. Чтение Git недоступно. Прогноз условный.")
    if "git_rule_shape" in report:
        print(RULE_LABELS[report["git_rule_shape"]])
        print("Проверены видимые правила агента build. Источник конкретного ответа не установлен.")
    print("В двух строках Git сравниваем команду оболочки с отдельным инструментом git_status.")
    print(f"{'Действие':42} {'Сейчас':14} {'Прогноз'}")
    for key, row in report["cases"].items():
        print(f"{LABELS[key]:42} {effects[row['current']]:14} {effects[row['proposed']]}")
    for field, title in (("extra_asks", "Новые запросы"), ("new_allows", "Новые разрешения"),
                         ("restored_allows", "При возврате снова разрешатся"),
                         ("unknown_cases", "Не удалось сравнить")):
        print(title + " — " + (", ".join(LABELS[k] for k in report[field]) or "нет"))
    for mode, effect in report["direct_shell"].items():
        print(f"{COMMANDS[mode]} напрямую через оболочку — {effects[effect]}.")
    if report["two_checks_ask"]:
        print("Обе проверки могут потребовать ответа — " +
              ", ".join(COMMANDS[m] for m in report["two_checks_ask"]))
    print("Правила касаются всего проекта. Проверены только примеры. Число окон неизвестно.")
    print("Настройки не изменены. Инструмент не подключён. Команда enable включает обычный профиль.")


def run_preview(workspace, as_json, filename=None, *, check_source=False):
    mode = "git-preview" if filename is None else "git-plan"
    try:
        report = inspect(workspace.resolve(strict=True), filename=filename, check_source=check_source)
    except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError,
            http.client.HTTPException, subprocess.SubprocessError):
        if as_json:
            print(json.dumps({"schema": 1, "mode": mode, "error": "unverified"}))
        else:
            print("Проверка Git не завершена. Проверьте установку, проект, прокси и OpenCode 2.4.6." +
                  (" Для --file нужен обычный файл внутри проекта без ссылок." if filename is not None else ""),
                  file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
        return 0
    if filename is not None:
        print_plan(report)
        return 0
    print("Проверка правил OpenCode 2.4.6. Инструмент git_status не включён.")
    print("Разрешение проекта git_read " + ("подтверждено." if report["git_read_confirmed"] else "не подтверждено."))
    for mode, row in report["cases"].items():
        print(f"{COMMANDS[mode]} — по правилам {EFFECT[row['permissions']]}, "
              f"с текущим доверием {EFFECT[row['with_current_trust']]}")
    print("Проверены решения по примерам. Статус Git не запрашивался. Число окон неизвестно.")
    return 0
