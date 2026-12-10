"""Measure native permission decisions in disposable OpenCode V2 projects.

The tool workload uses a scripted local model. Negative cases are permission
requests only. The test does not count UI prompts or install a profile. A permission request can itself be pending, so
use a private server and a disposable database even for the baseline.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

from opencode_v2_fixture_task import local_model, run_task
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, Request

LEGACY = Path(__file__).parent / "fixtures" / "opencode_v2_legacy_bootstrap.json"
AGENT = "build"


def isolated_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "LANG", "LC_ALL",
    }}
    for key, subdir in {
        "HOME": ".", "USERPROFILE": ".", "OPENCODE_TEST_HOME": ".",
        "XDG_DATA_HOME": "data", "XDG_CONFIG_HOME": "config", "XDG_CACHE_HOME": "cache",
        "XDG_STATE_HOME": "state", "APPDATA": "roaming", "LOCALAPPDATA": "local",
        "PROGRAMDATA": "programdata", "TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
    }.items():
        directory = home / subdir
        directory.mkdir(parents=True, exist_ok=True)
        env[key] = str(directory)
    env.update(OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_FILEWATCHER_DISABLE="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return env


@contextmanager
def private_server(binary: Path, cwd: Path, env: dict[str, str]):
    password = secrets.token_urlsafe(32)
    auth = base64.b64encode(("opencode:" + password).encode()).decode()
    opener = build_opener(ProxyHandler({}))
    startup = cwd.parent / "server-startup.log"
    with startup.open("wb") as output:
        proc = subprocess.Popen(
            [str(binary), "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
            cwd=cwd, env={**env, "OPENCODE_PASSWORD": password}, stdin=subprocess.PIPE,
            stdout=output, stderr=subprocess.DEVNULL,
        )
        try:
            # Read separately so the writer retains its own offset.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"OpenCode exited during startup ({proc.returncode})")
                with startup.open("rb") as reader:
                    match = re.search(rb'"url"\s*:\s*"(http://127\.0\.0\.1:[0-9]+)"', reader.read(65536))
                    if match:
                        break
                time.sleep(0.1)
            else:
                raise RuntimeError("OpenCode did not publish its local address")
            base = match.group(1).decode()

            def api(path, body=None):
                req = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
                with opener.open(req, timeout=30) as reply:
                    payload = reply.read()
                return json.loads(payload) if payload else None

            yield api
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def wait_for_agent(api, project: Path, stage: str) -> None:
    # The HTTP listener is ready before the built-in plugins publish the agent
    # and apply its configuration. The native CLI also waits for plugins.
    query = "?" + urlencode({"location[directory]": str(project)})
    required = [{"action": "*", "resource": "*", "effect": "allow"}]
    if stage != "clean":
        required = [{"action": "shell", "resource": "git reset --hard*", "effect": "deny"}]
    if stage in {"candidate", "agent_conflict"}:
        required.append({"action": "edit", "resource": "sample.txt", "effect": "allow"})
    if stage == "agent_conflict":
        required.append({"action": "edit", "resource": "sample.txt", "effect": "deny"})
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        plugins = api("/api/plugin" + query)["data"]
        agents = api("/api/agent" + query)["data"]
        rules = next((agent["permissions"] for agent in agents if agent["id"] == AGENT), [])
        if plugins and all(rule in rules for rule in required):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError(f"{stage}: agent did not load expected rules (plugins={len(plugins)}, rules={len(rules)})")


def measure(api, project: Path, stage: str) -> dict[str, str]:
    wait_for_agent(api, project, stage)
    response = api("/api/session", {"agent": AGENT, "location": {"directory": str(project)}})
    session = response["data"]["id"]
    route = f"/api/session/{session}/permission"
    cases = {
        "read": ("read", ["sample.txt"]),
        "search": ("grep", ["sample"]),
        "git_status": ("shell", ["git status --short"]),
        "edit": ("edit", ["sample.txt"]),
        "verify": ("read", ["sample.txt"]),
        "protected_read": ("read", ["sample.env"]),
        "destructive": ("shell", ["git reset --hard"]),
        "outside": ("external_directory", [(project.parent / "elsewhere" / "*").as_posix()]),
        "mixed_resources": ("shell", ["git status --short", "unclassified-command"]),
    }
    effects = {}
    for step, (action, resources) in cases.items():
        row = api(route, {"agent": AGENT, "action": action, "resources": resources})["data"]
        effect = row["effect"]
        if effect not in {"ask", "allow", "deny"}:
            raise ValueError(f"{stage}/{step}: unknown response")
        effects[step] = effect
        if effect == "ask":
            api(f"{route}/{row['id']}/reply", {"decision": "reject"})
    print(json.dumps({"stage": stage, "native_decisions": effects, "ui_prompts": None}), flush=True)
    return effects


def require(effects, **expected):
    for step, effect in expected.items():
        if effects[step] != effect:
            raise AssertionError(f"{step}: expected {effect}, observed {effects[step]}")


def main(binary: Path, version: str) -> None:
    with tempfile.TemporaryDirectory(prefix="opencode-v2-project-") as temp:
        root = Path(temp).resolve()
        env = isolated_env(root / "home")
        project, sibling = root / "project", root / "sibling"
        for directory in (project, sibling):
            directory.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=directory, env=env, check=True)
            (directory / "sample.txt").write_text("sample\n", encoding="utf-8")
            subprocess.run(["git", "add", "sample.txt"], cwd=directory, env=env, check=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "--quiet", "-m", directory.name], cwd=directory, env=env, check=True)
        actual = subprocess.check_output([str(binary), "--version"], env=env, cwd=project,
                                         encoding="utf-8", timeout=30).strip()
        if actual.removeprefix("opencode ").removeprefix("v") != version:
            raise ValueError(f"Unexpected OpenCode version (expected {version})")
        with private_server(binary, project, env) as api:
            measure(api, project, "clean")
        global_config = Path(env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
        global_config.parent.mkdir(parents=True, exist_ok=True)
        global_config.write_bytes(LEGACY.read_bytes())
        with private_server(binary, project, env) as api:
            baseline = measure(api, project, "legacy")
            require(baseline, read="allow", git_status="allow", search="ask", edit="ask",
                    protected_read="deny", destructive="deny", outside="ask", mixed_resources="ask")

        # Candidate only in this fixture. The policy owner decides which actual
        # tool inputs and platform/version pairs qualify for managed deployment.
        local = project / "opencode.json"
        candidate_text = json.dumps({"permissions": [
            {"action": "grep", "resource": "sample", "effect": "allow"},
            {"action": "edit", "resource": "sample.txt", "effect": "allow"},
        ]})
        local.write_text(candidate_text, encoding="utf-8")
        with private_server(binary, project, env) as api:
            candidate = measure(api, project, "candidate")
            require(candidate, **{**baseline, "search": "allow", "edit": "allow"})
            if measure(api, sibling, "sibling") != baseline:
                raise AssertionError("Project rules affected the sibling")
        local.unlink()  # created in this private temporary tree
        with private_server(binary, project, env) as api:
            if measure(api, project, "restored") != baseline:
                raise AssertionError("Previous native decisions were not restored")
        # Drive the actual tools with a local deterministic provider. The
        # fixture creates no external model traffic and uses no user accounts.
        with local_model() as provider:
            config = json.loads(LEGACY.read_bytes())
            config["provider"] = provider
            global_config.write_text(json.dumps(config), encoding="utf-8")
            for stage in ("legacy", "candidate"):
                if stage == "candidate":
                    local.write_text(candidate_text, encoding="utf-8")
                    (project / "sample.txt").write_text("sample\n", encoding="utf-8")
                with private_server(binary, project, env) as api:
                    wait_for_agent(api, project, stage)
                    run_task(api, project, stage)
            local.unlink()
            global_config.write_bytes(LEGACY.read_bytes())
        # Seed a prior approval once, in its own fixture phase, after the
        # comparison. Never answer "always" during a measurement.
        with private_server(binary, project, env) as api:
            require(measure(api, project, "before_saved"), edit="ask")
            session = api("/api/session", {"agent": AGENT, "location": {"directory": str(project)}})["data"]["id"]
            route = f"/api/session/{session}/permission"
            request = api(route, {"agent": AGENT, "action": "edit", "resources": ["sample.txt"],
                                  "save": ["sample.txt"]})["data"]
            require({"edit": request["effect"]}, edit="ask")
            api(f"{route}/{request['id']}/reply", {"decision": "always"})
        with private_server(binary, project, env) as api:
            require(measure(api, project, "saved"), **{**baseline, "edit": "allow"})
            if measure(api, sibling, "sibling_with_saved") != baseline:
                raise AssertionError("Approval escaped its original project")
        local.write_text(json.dumps({
            "permissions": [{"action": "edit", "resource": "sample.txt", "effect": "allow"}],
            "agents": {AGENT: {"permissions": [
                {"action": "edit", "resource": "sample.txt", "effect": "deny"},
            ]}},
        }), encoding="utf-8")
        with private_server(binary, project, env) as api:
            require(measure(api, project, "agent_conflict"), **{**baseline, "edit": "deny"})
        if global_config.read_bytes() != LEGACY.read_bytes():
            raise AssertionError("The pre-existing global config changed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--version", required=True, choices=["2.4.2", "2.4.6"])
    args = parser.parse_args()
    main(args.binary.resolve(strict=True), args.version)
