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
from setup_project_preview import layers, server
from setup_workspace_trust import WorkspaceTrustProvider, _outside_workspace, _plain_stat, observe_workspace
from toolchain_state import canonical_state_dir

CORE = Path(__file__).resolve().parent
# Совместимая пара из opencode_permissions 9c1104fa и agent-toolchain ab3c9e02.
PINS = {
    "templates/git-status-v2/profile.js": "3a7c0f933d8b43ce3d3a58315ffe727f346e604a8a7d2184f327813e8e8b4edb",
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


def permissions(api, root):
    stamp = layers(api, False)
    session = api("/api/session", {"agent": "build", "title": "Проверка разрешений Git",
                                   "location": {"directory": str(root)}})["data"]["id"]
    require(re.fullmatch(r"ses_[a-zA-Z0-9_-]+", session))
    route = f"/api/session/{session}"
    rows = {}
    try:
        for mode, command in COMMANDS.items():
            row = rows[mode] = {}
            for action, resource in (("git_status", mode), ("shell", command)):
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


def forecast(enabled, trusted, before, limited):
    result = {"schema": 1, "mode": "git-preview", "version": "2.4.6", "agent": "build",
              "profile_enabled": enabled, "git_read_confirmed": trusted, "tool_enabled": False,
              "ui_prompts": None, "cases": {}}
    for mode in COMMANDS:
        original, candidate = before[mode], limited[mode]
        for pair in (original, candidate):
            require(set(pair) == {"git_status", "shell"} and
                    all(item in ("allow", "ask", "deny") for item in pair.values()))
        # Запрет сильнее вопроса. Исчезновение вопроса после смены правил не даёт разрешения.
        both = [*original.values(), *candidate.values()]
        decision = ("deny" if "deny" in both else "ask" if "ask" in both else "allow")
        result["cases"][mode] = {"original": original, "limited": candidate,
                                 "permissions": decision, "with_current_trust": decision if trusted else "unavailable"}
    return result


def command_paths(root, command):
    # В Windows для установки через npm возможны два пути — Node.js и сам сценарий.
    require(len(command) in (1, 2))
    for arg in command:
        path = Path(arg)
        require(path.is_absolute() and not path.resolve(strict=True).is_relative_to(root))


def inspect(root):
    require(sys.platform in ("win32", "linux") and platform.machine().lower() in ("amd64", "x86_64"))
    initial = conditions(root)
    with proxy_tools.project_probe_environment() as env:
        require(not env.get("OPENCODE_CONFIG_CONTENT"))
        _, command = guarded_opencode_target()
        command_paths(root, command)
        version = subprocess.run([*command, "--version"], env=env, cwd=root, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=10, check=True).stdout.strip()
        require(profile.version_number(version) == "2.4.6")
        with server(command, root, env) as api:
            original, stamp = permissions(api, root)
        overlay = {"policies": [{"action": "experimental.permission.save", "resource": name, "effect": "deny"}
                                for name in ("git_status:*", "shell:git status*", "edit:*")]}
        with server(command, root, {**env, "OPENCODE_CONFIG_CONTENT": json.dumps(overlay)}) as api:
            limited, current = permissions(api, root)
        require(current == stamp and conditions(root) == initial)
        return forecast(initial[2], initial[3] is not None, original, limited)


def run_preview(workspace, as_json):
    try:
        report = inspect(workspace.resolve(strict=True))
    except (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError,
            http.client.HTTPException, subprocess.SubprocessError):
        if as_json:
            print(json.dumps({"schema": 1, "mode": "git-preview", "error": "unverified"}))
        else:
            print("Проверка Git не завершена. Проверьте установку, проект, прокси и OpenCode 2.4.6.",
                  file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
        return 0
    print("Проверка правил OpenCode 2.4.6. Инструмент git_status не включён.")
    print("Разрешение проекта git_read " + ("подтверждено." if report["git_read_confirmed"] else "не подтверждено."))
    for mode, row in report["cases"].items():
        print(f"{COMMANDS[mode]} — по правилам {EFFECT[row['permissions']]}, "
              f"с текущим доверием {EFFECT[row['with_current_trust']]}")
    print("Проверены решения по примерам. Статус Git не запрашивался. Число окон неизвестно.")
    return 0
