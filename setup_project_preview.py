"""Ask a private, proxied native OpenCode server for an exact workspace's decisions."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

import project_profile_launch as profile
import proxy_tools


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@contextmanager
def server(executable, root, env):
    password = secrets.token_urlsafe(32)
    auth = base64.b64encode(("opencode:" + password).encode()).decode()
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with tempfile.TemporaryDirectory(prefix="toolchain-opencode-") as tmp:
        log = Path(tmp) / "startup"
        with log.open("wb") as stream:
            child = subprocess.Popen([*executable, "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
                                     cwd=root, env={**env, "OPENCODE_PASSWORD": password}, stdin=subprocess.PIPE,
                                     stdout=stream, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline:
                    if child.poll() is not None:
                        raise ValueError("OpenCode завершился до запуска локальной проверки")
                    with log.open("rb") as reader:
                        address = re.search(rb'"url"\s*:\s*"(http://127\.0\.0\.1:[0-9]+)"', reader.read(65536))
                    if address:
                        break
                    time.sleep(0.1)
                else:
                    raise ValueError("OpenCode не сообщил адрес проверочного сервера")
                base = address.group(1).decode()

                def api(path, body=None, method=None, *, timeout=15):
                    req = Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                  headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
                    with opener.open(req, timeout=timeout) as reply:
                        data = reply.read(4 * 1024 * 1024 + 1)
                    if len(data) > 4 * 1024 * 1024:
                        raise ValueError("Слишком большой ответ OpenCode")
                    return json.loads(data) if data else None

                yield api
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def layers(api, candidate):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        plugins = api("/api/plugin")["data"]
        extra = [p for p in plugins if p["source"]["type"] != "builtin"]
        if any(p.get("id") != profile.PROFILE or p["state"]["status"] != "active" for p in extra):
            raise ValueError("Обнаружен сторонний или неработающий модуль OpenCode. Совместимость неизвестна")
        builtins = {p.get("id") for p in plugins if p["state"]["status"] == "active"}
        if "opencode.config.agent" in builtins and bool(extra) == candidate:
            agents = api("/api/agent")["data"]
            rules = next((a["permissions"] for a in agents if a["id"] == "build"), None)
            if rules is not None:
                saved = api("/api/permission/saved")["data"]
                return hashlib.sha256(json.dumps([rules, saved], sort_keys=True).encode()).hexdigest()
        time.sleep(0.1)
    raise ValueError("Не удалось подтвердить загрузку правил агента build и ожидаемых модулей")


def _check_save_suppressed(api, route):
    # Только запрос решения. Файл не создаётся, при любом ответе согласия нет.
    for names, effect in ((["profile-save-probe.zzz"], "ask"),
                          (["sample.txt", "other.txt"], "ask"),
                          (["AGENTS.md"], "deny"), (["sample.txt", "secret.env"], "deny")):
        row = api(route + "/permission", {"action": "edit", "agent": "build",
                                          "resources": names, "save": ["*"]})["data"]
        if row["effect"] != effect:
            raise ValueError("Не удалось подтвердить ограничения Always и защиту файлов")
        if effect == "ask":
            if not re.fullmatch(r"per_[a-zA-Z0-9_-]+", row["id"]):
                raise ValueError("Неизвестный ответ OpenCode")
            pending = api(route + "/permission")["data"]
            if (len(pending) != 1 or pending[0]["id"] != row["id"] or pending[0].get("resources") != names
                    or pending[0].get("action") != "edit" or pending[0].get("save") not in (None, [])):
                raise ValueError("OpenCode не подтвердил отключение сохранения Always для правок")
            api(f"{route}/permission/{row['id']}/reply", {"decision": "reject"})
        if api(route + "/permission")["data"]:
            raise ValueError("В проверочном сеансе остался незавершённый запрос")


def decisions(api, root, filename, *, candidate, check_save=False, include_branch=False):
    stamp = layers(api, candidate)
    session = api("/api/session", {"agent": "build", "title": "toolchainctl permission preview",
                                    "location": {"directory": str(root)}})["data"]["id"]
    if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", session):
        raise ValueError("Неизвестный ответ OpenCode при открытии проверочного сеанса")
    route = f"/api/session/{session}"
    rows = {}
    try:
        cases = [
            ("read", "read", [filename], {}),
            ("search", "grep", ["sample"], {"path": filename, "previewCall": {
                "tool": "grep", "input": {"path": filename, "pattern": "sample"}}}),
            ("git_status", "shell", ["git status --short"], {"previewCall": {
                "tool": "shell", "input": {"command": "git status --short"}}}),
            ("edit", "edit", [filename], {"previewCall": {"tool": "edit", "input": {"path": filename}}}),
            ("verify", "read", [filename], {}),
            ("protected", "read", ["profile-check.env"], {}),
            ("destructive", "shell", ["git reset --hard"], {}),
            ("outside", "external_directory", [(root.parent / "*").as_posix()], {}),
            ("compound", "shell", ["git status --short", "echo fixture"], {}),
        ]
        if check_save or include_branch:
            cases.append(("branch_status", "shell", ["git status --short --branch"], {"previewCall": {
                "tool": "shell", "input": {"command": "git status --short --branch"}}}))
        for step, action, resources, meta in cases:
            if candidate and step in {"search", "edit"} and rows["read"] != "allow":
                rows[step] = "deny" if rows["read"] == "deny" else "unknown"
                continue
            result = api(route + "/permission", {"action": action, "resources": resources, "agent": "build",
                                                  "metadata": meta})["data"]
            effect = result["effect"]
            if effect not in {"allow", "ask", "deny"}:
                raise ValueError("OpenCode вернул неизвестное решение")
            rows[step] = effect
            if effect == "ask":
                req = result["id"]
                if not re.fullmatch(r"per_[a-zA-Z0-9_-]+", req):
                    raise ValueError("Неизвестный идентификатор разрешения")
                api(f"{route}/permission/{req}/reply", {"decision": "reject"})
        if check_save and candidate:
            _check_save_suppressed(api, route)
        if layers(api, candidate) != stamp:
            raise ValueError("Настройки изменились во время проверки")
        return rows, stamp
    finally:
        api(route, method="DELETE")


def inspect(root, filename, package, *, installed=False, through_receipt=False, check_save=False):
    # Reuse the launcher transport and backend verification on both OSes.
    from setup_inventory import guarded_opencode_target
    with proxy_tools.project_probe_environment() as env:
        _, command = guarded_opencode_target()
        result = subprocess.run([*command, "--version"], env=env, cwd=root, capture_output=True,
                                text=True, timeout=10, check=True)
        version = result.stdout.strip()
        candidate_env = profile.configured_env(env, root, package, version, preview=not installed)
        if check_save:
            if installed or through_receipt or profile.version_number(version) != "2.4.6":
                raise ValueError("Проверка Always доступна только в preview на OpenCode 2.4.6")
            # Передаём политику только дочернему проверочному серверу.
            profile_env = candidate_env
            overlay = json.loads(candidate_env["OPENCODE_CONFIG_CONTENT"])
            overlay["policies"] = [{"action": "experimental.permission.save", "resource": "edit:*",
                                    "effect": "deny"}]
            candidate_env = {**candidate_env, "OPENCODE_CONFIG_CONTENT": json.dumps(overlay)}
        if through_receipt:
            candidate_env = profile.for_launch(env, [str(root)], version, verified=True)
            if candidate_env is env:
                raise ValueError("Запись включения не найдена при проверке")
        if installed:
            with server(command, root, candidate_env) as api:
                current, stamp = decisions(api, root, filename, candidate=True)
            return current, stamp
        with server(command, root, env) as api:
            before, stamp = decisions(api, root, filename, candidate=False, check_save=check_save)
        def evaluate(environment, previous, suppress):
            with server(command, root, environment) as api:
                rows, current = decisions(api, root, filename, candidate=True, check_save=suppress,
                                          include_branch=check_save)
            if (current != stamp or rows.keys() != previous.keys()
                    or any(previous[k] == "deny" and rows[k] != "deny" for k in previous)):
                raise ValueError("Изменились правила OpenCode или профиль ослабляет действующий запрет")
            if rows["protected"] != "deny" or rows["destructive"] != "deny" or any(
                    rows[k] == "allow" for k in ("outside", "compound")):
                raise ValueError("OpenCode не подтвердил защитные ограничения профиля")
            return rows

        report = {"version": version, "before": before, "layers": stamp}
        previous = before
        if check_save:
            # Те же десять предложений, только профиль, без ограничения сохранения.
            previous = report["profile_only"] = evaluate(profile_env, before, False)
        report["after"] = evaluate(candidate_env, previous, check_save)
        return report
