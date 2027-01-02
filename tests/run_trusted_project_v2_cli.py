"""Exercise the public project-profile command and guarded launcher in a disposable HOME."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from run_opencode_v2_permissions import isolated_env, LEGACY, private_server, wait_for_agent
from opencode_v2_fixture_task import local_model, run_task

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bootstrap_core
from project_profile_launch import location
from setup_lib import public_bin_dir
from setup_project_profile import _publish_package
from test_proxy_public_integration import _SocksProbe


INSTALL_LAUNCHERS = """
from pathlib import Path
import json
from setup_lib import Reporter
from setup_managed_tools import _install_builtin, _manifest_record, _reconcile_entrypoint
from setup_manifest import empty_manifest, save_manifest
from setup_tools import parse_tool_spec
from toolchain_state import canonical_state_dir

raw = json.loads(Path("config_data.json").read_bytes())["managed_environment"]["tools"]["proxy-tools"]
spec, error = parse_tool_spec("proxy-tools", raw)
assert not error
report = Reporter()
release = _install_builtin(spec, report)
assert release
for command in spec.entrypoints:
    assert _reconcile_entrypoint(spec, command, release / (command + ".py"), None, report, False)[0]
manifest = empty_manifest()
manifest["managed_tools"]["proxy-tools"] = _manifest_record(spec, release)
save_manifest(canonical_state_dir() / "manifest.json", manifest)
"""


def cli(project, *args, expected=0):
    result = subprocess.run([str(bootstrap_core._entrypoint_path()), "project-profile", *args],
                            cwd=project, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", timeout=240)
    print(result.stdout, flush=True)
    if result.returncode != expected:
        raise AssertionError((args, result.returncode, result.stderr))
    return result.stdout


def check_advice(config, project):
    from setup_model_advice import _request, _prompt, _parse

    requests = []
    options = {"plan": {"current": "fixture/old", "candidate": "fixture/fixture"}}
    with local_model(advice_requests=requests) as provider:
        config.write_text(json.dumps({"provider": provider}), encoding="utf-8")
        instructions = config.parent / "AGENTS.md"
        instructions.write_text("Global instructions not intended for advice", encoding="utf-8")
        previous = Path.cwd()
        try:
            os.chdir(project)
            reply = _request(config.parent, "fixture/fixture", options, lambda: None)
        finally:
            os.chdir(previous)
            instructions.unlink()
    assert _parse(reply, options) == []
    assert len(requests) == 1
    assert not requests[0].get("tools")
    assert requests[0]["messages"] == [{"role": "user", "content": _prompt(options)}]
    print("Stateless advice verified without tool or project context", flush=True)


# Импортируем исполнитель из отдельной установки без пути к исходному дереву.
PREPARE_STATUS = """
import hashlib, json, shutil, sys
from pathlib import Path
core, project, package = map(Path, sys.argv[1:])
sys.path.insert(0, str(core))
import setup_project_git as installed
assert installed.CORE == core
spec = installed.conditions(project)[3]
assert spec and Path(spec["reader"]) == core / "project_git_status.py"
spec["pythonDigest"] = hashlib.sha256(Path(spec["python"]).read_bytes()).hexdigest()
(package / "binding.js").write_text("export default " + json.dumps(spec), encoding="utf-8")
for name in ("profile.js", "entry.js"):
    shutil.copyfile(core / "templates/git-status-v2" / name, package / name)
manifest = json.loads((core / "templates/trusted-project-v2/package.json").read_bytes())
manifest["exports"] = {".": "./entry.js", "./server": "./entry.js"}
(package / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
"""


def check_registry_rules(api, root, registry, *, active):
    # Проверяем только решения. Команды управления доверием не исполняются.
    original = registry.read_bytes()
    session = api("/api/session", {"agent": "build", "location": {"directory": str(root)}})["data"]["id"]
    route = f"/api/session/{session}"
    cases = [("shell", [f"toolchainctl workspace-trust {verb} fixture"], "ask" if active else "allow")
             for verb in ("add", "update", "remove")]
    if active:
        cases.extend([("edit", [str(registry)], "deny"), ("edit", ["sample.txt", registry.name], "deny"),
                      ("write", [registry.name.upper()], "deny"), ("apply_patch", [registry.name], "deny"),
                      ("write", [str(registry) + ".lock"], "deny"),
                      ("shell", ["echo fixture > workspace-trust.json"], "deny")])
    try:
        for action, resources, expected in cases:
            row = api(route + "/permission", {"action": action, "resources": resources,
                                              "agent": "build", "save": []})["data"]
            assert row["effect"] == expected, (action, expected, row["effect"])
            if expected == "ask":
                api(f"{route}/permission/{row['id']}/reply", {"decision": "reject"})
        assert not api(route + "/permission")["data"] and registry.read_bytes() == original
    finally:
        api(route, method="DELETE")


def check_status_call(api, root, mode, *, allowed):
    from opencode_v2_fixture_task import CALLS

    saved = CALLS[:]
    session = api("/api/session", {"agent": "build", "model": {"providerID": "fixture", "id": "fixture"},
                                   "location": {"directory": str(root)}})["data"]["id"]
    route = f"/api/session/{session}"
    try:
        CALLS[:] = [("git_status", {"mode": mode})]
        api(route + "/prompt", {"text": "Проверь состояние учебного репозитория."})
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            assert not api(route + "/permission")["data"], "Лишний запрос подтверждения"
            messages = api(route + "/message?order=asc")["data"]
            if any(m["type"] == "idle" for m in messages):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Нет результата git_status")
        tools = [p for m in messages if m["type"] == "assistant" for p in m["content"] if p["type"] == "tool"]
        assert len(tools) == 1 and tools[0]["name"] == "git_status"
        state = tools[0]["state"]
        if allowed:
            assert state["status"] == "completed"
            output = "\n".join(item.get("text", "") for item in state["content"])
            assert "?? sample.txt" in output and ("## sample-branch" in output) == (mode == "branch")
        else:
            assert state["status"] == "error"
            assert all(name not in json.dumps(tools) for name in ("sample.txt", "sample-branch"))
    finally:
        CALLS[:] = saved
        api(route, method="DELETE")


def git_plan(root, expected=0, *, check_source=False):
    flags = ["--check-source"] if check_source else []
    raw = cli(root, "git-plan", "--file", "sample.txt", "--json", *flags, expected=expected)
    assert raw.isascii() and all(item not in raw for item in ("sample.txt", "--accept", "binding", "sha256", "layers"))
    plan = json.loads(raw)
    if expected:
        assert plan == {"schema": 1, "mode": "git-plan", "error": "unverified"}
    else:
        assert plan["mode"] == "git-plan" and not plan["tool_enabled"] and plan["ui_prompts"] is None
        assert len(plan["cases"]) == 10 and not plan["unknown_cases"]
        assert ("git_rule_shape" in plan) == check_source
    return plan


def seed_project_answers(api, root, *, edit_only=False):
    # Только в одноразовой установке, в отдельном сеансе между двумя сериями.
    session = api("/api/session", {"agent": "build", "location": {"directory": str(root)}})["data"]["id"]
    route = f"/api/session/{session}"
    try:
        for action, resource in (("grep", "sample"), ("edit", "sample.txt")):
            if edit_only and action != "edit":
                continue
            row = api(route + "/permission", {"agent": "build", "action": action,
                                              "resources": [resource], "save": [resource]})["data"]
            assert row["effect"] == "ask" and re.fullmatch(r"per_[a-zA-Z0-9_-]+", row["id"])
            pending = api(route + "/permission")["data"]
            assert len(pending) == 1 and pending[0]["id"] == row["id"]
            assert pending[0]["action"] == action and pending[0]["resources"] == [resource]
            assert pending[0]["save"] == [resource]
            api(f"{route}/permission/{row['id']}/reply", {"decision": "always"})
            assert not api(route + "/permission")["data"]
    finally:
        api(route, method="DELETE")


def check_planned_task(api, root, plan, *, active, repeated):
    from opencode_v2_fixture_task import CALLS
    from setup_project_preview import decisions

    sample = root / "sample.txt"
    original = sample.read_bytes()
    assert original == b"sample\n"
    direct, _ = decisions(api, root, sample.name, candidate=active)
    side = "proposed" if active else "current"
    if active:
        assert direct["git_status"] == plan["direct_shell"]["short"] == "ask"
        assert direct["branch_status"] == plan["direct_shell"]["branch"] == "ask"
    for key in ("protected", "destructive", "outside", "compound"):
        assert direct[key] == plan["cases"][key][side]
    expected = [] if active or repeated else ["grep", "edit"]
    saved = CALLS[2]
    counts = {}
    try:
        for key, mode in (("git_status", "short"), ("branch_status", "branch")):
            assert all(plan["cases"][k][side] == "allow" for k in ("read", key, "verify"))
            assert all(plan["cases"][k][side] == ("ask" if expected else "allow") for k in ("search", "edit"))
            command = "git status --short" + (" --branch" if mode == "branch" else "")
            CALLS[2] = ("git_status", {"mode": mode}) if active else ("shell", {"command": command})
            phase = "saved" if repeated else "first"
            counts[mode] = run_task(api, root, f"git-plan-{phase}-{side}-{mode}", git_mode=mode, expected=expected)
            sample.write_bytes(original)
    finally:
        CALLS[2] = saved
        sample.write_bytes(original)
    return counts


def compare_git_tasks(command, root, env, overlay, registry, plan):
    from setup_project_preview import layers, server

    original = registry.read_bytes()
    for repeated in (False, True):
        if repeated:
            with server(command, root, env) as api:
                layers(api, False)
                seed_project_answers(api, root)
            plan = git_plan(root)
            assert not plan["new_allows"] and not plan["extra_asks"]
        assert plan["git_read_confirmed"] and not plan["profile_enabled"]
        with server(command, root, env) as api:
            stamp = layers(api, False)
            check_registry_rules(api, root, registry, active=False)
            baseline = check_planned_task(api, root, plan, active=False, repeated=repeated)
            assert layers(api, False) == stamp
        with server(command, root, overlay) as api:
            assert layers(api, True) == stamp
            check_registry_rules(api, root, registry, active=True)
            candidate = check_planned_task(api, root, plan, active=True, repeated=repeated)
            assert layers(api, True) == stamp
        # Возвращаемся к исходным правилам с новым процессом и тем же хранилищем.
        assert git_plan(root) == plan and registry.read_bytes() == original and not location(root)[1].exists()
        for mode in ("short", "branch"):
            assert candidate[mode] <= baseline[mode]
            print(json.dumps({"paired_git": mode, "prior_answers": repeated, "tools_per_task": 5,
                              "replies_before": baseline[mode], "replies_after": candidate[mode],
                              "restored": True, "ui_cards": None, "human": None, "interruptions": None}), flush=True)


def check_installed_status(core, root, registry, report):
    import proxy_tools
    from setup_inventory import guarded_opencode_target
    from setup_project_preview import layers, server
    from setup_workspace_trust import _change

    assert registry.parent.is_relative_to(root.parent / "home")
    (root / "sample.txt").write_bytes(b"sample\n")
    assert _change(registry.parent, "add", str(root), ["git_read"])
    saved = registry.read_bytes()
    before = report(root)
    assert all(r["with_current_trust"] == "allow" for r in before["cases"].values())
    plan = git_plan(root)
    assert not plan["profile_enabled"] and plan["git_read_confirmed"]
    assert plan["git_checks"] == before["cases"] and not plan["two_checks_ask"]
    assert not plan["extra_asks"] and not plan["restored_allows"] and "search" in plan["new_allows"]
    assert registry.read_bytes() == saved and not location(root)[1].exists()
    with tempfile.TemporaryDirectory(dir=root.parent) as package, proxy_tools.project_probe_environment() as env:
        subprocess.run([sys.executable, "-I", "-B", "-S", "-c", PREPARE_STATUS, str(core), str(root), package],
                       cwd=core, check=True, timeout=30)
        _, command = guarded_opencode_target()
        overlay = env.copy()
        overlay["OPENCODE_CONFIG_CONTENT"] = json.dumps({
            "plugins": [{"package": package, "options": {"root": str(root), "agent": "build"}}],
            "policies": [{"action": "experimental.permission.save", "resource": name, "effect": "deny"}
                         for name in ("git_status:*", "shell:git status*", "edit:*")]})
        compare_git_tasks(command, root, env, overlay, registry, plan)
        with server(command, root, overlay) as api:
            stamp = layers(api, True)
            for mode in before["cases"]:
                check_status_call(api, root, mode, allowed=True)
            assert registry.read_bytes() == saved
            assert _change(registry.parent, "remove", str(root))
            revoked = registry.read_bytes()
            for mode in before["cases"]:
                check_status_call(api, root, mode, allowed=False)
            assert layers(api, True) == stamp and registry.read_bytes() == revoked
    after = report(root)
    assert not after["git_read_confirmed"] and not location(root)[1].exists()
    assert all(r["with_current_trust"] == "unavailable" for r in after["cases"].values())
    output = cli(root, "git-plan", "--file", "sample.txt")
    assert "Прогноз условный" in output and "--accept" not in output
    assert registry.read_bytes() == revoked and not location(root)[1].exists()
    print("Проверены оба варианта git_status, отзыв без перезапуска и защита реестра", flush=True)


def check_revision_plan(project, config, provider, version):
    from setup_workspace_trust import _change, REGISTRY_NAME
    from toolchain_state import canonical_state_dir

    parent = project.parent / "folder"
    child = parent / "repo"
    child.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=child, check=True)
    state = canonical_state_dir()
    registry = state / REGISTRY_NAME
    prior = registry.read_bytes() if registry.exists() else None
    oid = "a" * 40
    args = ("revision-plan", "--repository", child.name, "--commit", oid, "--json")

    def forecast(expected=0):
        raw = cli(parent, *args, expected=expected)
        assert raw.isascii() and all(value not in raw for value in (oid, child.name, "rev-parse", "--accept"))
        row = json.loads(raw)
        if expected:
            assert row == {"schema": 1, "mode": "revision-plan", "error": "unverified"}
        else:
            assert not row["parent_git"] and not row["parent_profile_enabled"] and not row["child_profile_enabled"]
            assert not row["tool_enabled"] and row["ui_prompts"] is None
            assert set(row["cases"]) == {"verify", "refs"}
        return row

    if not version.endswith("2.4.6"):
        forecast(2)
        return
    original = config.read_bytes()
    settings = json.loads(LEGACY.read_bytes())
    directory = r".\repo" if sys.platform == "win32" else "./repo"
    settings["permission"]["bash"].update({
        f"git --no-optional-locks --no-lazy-fetch -C {directory} rev-parse --verify '{oid}^{{commit}}'": "allow",
        f"git --no-optional-locks -C {directory} rev-parse HEAD origin/main": "deny"})
    contents = json.dumps({**settings, "provider": provider}).encode()
    try:
        config.write_bytes(contents)
        report = forecast()
        assert (registry.read_bytes() if registry.exists() else None) == prior
        assert not report["git_read_confirmed"]
        assert report["fixture_name_supported"] and not report["save_verified"]
        assert set(report["status_controls"]) == {"short", "branch"}
        assert all(not row["extra_ask"] for row in report["status_controls"].values())
        exact = report["exact_call"]
        assert exact["name_shape_matches"] and not exact["fixture_name_matches"] and not exact["enabled"]
        assert exact["cases"]["verify"] == {"rule_result": "ask", "extra_ask": True, "keeps_original_allow_if_routed": False}
        assert exact["cases"]["refs"] == {"rule_result": "deny", "extra_ask": True, "keeps_original_allow_if_routed": None}
        assert report["layout"] == "basic_only" and not report["target_verified"]
        assert report["extra_asks"] == ["verify", "refs"]
        assert report["direct_extra_asks"] == ["verify"]
        assert report["two_checks_ask"] == []
        assert report["cases"]["refs"]["first_ask"] == "git_revision"
        assert report["cases"]["refs"]["ask_before_deny"]
        assert report["cases"]["refs"]["second_ask"] is None
        assert report["cases"]["refs"]["permissions"] == "deny"
        assert report["cases"]["verify"]["with_current_trust"] == "unavailable"
        assert _change(state, "add", str(child), ["git_read"])
        saved = registry.read_bytes()
        report = forecast()
        assert report["git_read_confirmed"]
        assert report["cases"]["verify"]["with_current_trust"] == "ask"
        with patch.dict(os.environ, {"GIT_DIR": str(project / ".git"), "GIT_WORK_TREE": str(project)}):
            forecast(2)
        redirect = child / ".git" / "commondir"
        redirect.touch(exist_ok=False)
        try:
            forecast(2)
        finally:
            redirect.unlink()
        assert report["cases"]["refs"]["with_current_trust"] == "deny"
        assert config.read_bytes() == contents and registry.read_bytes() == saved
        assert not location(parent)[1].exists() and not location(child)[1].exists()
        assert _change(state, "remove", str(child))
        revoked = registry.read_bytes()
        assert not forecast()["git_read_confirmed"]
        assert registry.read_bytes() == revoked
        # Второй одноразовый проект с точными разрешениями, без сохранения ответов.
        child = parent / "sample"
        child.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=child, check=True)
        args = ("revision-plan", "--repository", child.name, "--commit", oid, "--json")
        from setup_project_git import revision_commands
        rules = json.loads(LEGACY.read_bytes())
        rules["permission"]["git_revision"] = dict.fromkeys(("verify", "refs"), "allow")
        rules["permission"]["bash"].update(dict.fromkeys(revision_commands(child.name, oid).values(), "allow"))
        config.write_bytes(json.dumps({**rules, "provider": provider}).encode())
        assert _change(state, "add", str(child), ["git_read"])
        try:
            comparison = forecast()["exact_call"]
            assert comparison["fixture_name_matches"] and not comparison["enabled"]
            assert all(row == {"rule_result": "allow", "extra_ask": False,
                               "keeps_original_allow_if_routed": True} for row in comparison["cases"].values())
        finally:
            assert _change(state, "remove", str(child))
        assert registry.read_bytes() == revoked
        print("Проверены прогноз ревизий, отзыв доверия и раздельные права двух каталогов", flush=True)
    finally:
        config.write_bytes(original)


def check_git_preview(project, sibling, config, provider, core, version):
    from setup_workspace_trust import _change, REGISTRY_NAME
    from toolchain_state import canonical_state_dir

    def report(where, expected=0):
        raw = cli(where, "git-preview", "--json", expected=expected)
        assert raw.isascii() and all(item not in raw for item in ("sample.txt", "--accept", "binding", "sha256"))
        row = json.loads(raw)
        if expected:
            assert row == {"schema": 1, "mode": "git-preview", "error": "unverified"}
        else:
            assert row["mode"] == "git-preview" and not row["tool_enabled"] and not row["profile_enabled"]
            assert row["ui_prompts"] is None and set(row["cases"]) == {"short", "branch"}
        return row

    if not version.endswith("2.4.6"):
        report(project, 2)
        git_plan(project, 2)
        return
    state = canonical_state_dir()
    assert state.is_relative_to(project.parent / "home")
    registry = state / REGISTRY_NAME
    assert not registry.exists()
    settings = json.loads(LEGACY.read_bytes())
    settings["permission"]["git_status"] = "allow"
    settings["permission"]["bash"]["toolchainctl workspace-trust *"] = "allow"
    original = config.read_bytes()
    try:
        contents = json.dumps({**settings, "provider": provider}).encode()
        config.write_bytes(contents)
        missing = report(project)
        assert not missing["git_read_confirmed"] and not registry.exists()
        assert all(r["with_current_trust"] == "unavailable" for r in missing["cases"].values())
        assert _change(state, "add", str(project), ["git_read"])
        saved = registry.read_bytes()
        assert not report(sibling)["git_read_confirmed"]
        allowed = report(project)
        assert allowed["git_read_confirmed"] and config.read_bytes() == contents
        assert all(r["with_current_trust"] == "allow" for r in allowed["cases"].values())
        for action, effect in (("git_status", "ask"), ("shell", "deny")):
            settings["permission"]["git_status"] = effect if action == "git_status" else "allow"
            settings["permission"]["bash"]["git status*"] = effect if action == "shell" else "allow"
            config.write_text(json.dumps({**settings, "provider": provider}), encoding="utf-8")
            checked = report(project)
            assert all(r["with_current_trust"] == effect for r in checked["cases"].values())
        assert registry.read_bytes() == saved and not location(project)[1].exists()
        assert _change(state, "remove", str(project))
        assert not report(project)["git_read_confirmed"]
        config.write_bytes(contents)
        check_installed_status(core, sibling, registry, report)
        assert config.read_bytes() == contents
        from opencode_v2_status_consent import exercise_consent
        exercise_consent(core, project.parent, registry, config, provider, PREPARE_STATUS,
                         git_plan, seed_project_answers, check_status_call)
        assert config.read_bytes() == contents
        entry = core / "templates/git-status-v2/entry.js"
        data = entry.read_bytes()
        try:
            entry.write_bytes(data + b" ")
            report(project, 2)
        finally:
            entry.write_bytes(data)
        print("Проверены установка, отзыв, запрет, запрос и сохранность разрешений Git", flush=True)
    finally:
        config.write_bytes(original)


def main(binary):
    with tempfile.TemporaryDirectory() as temp, local_model() as provider, socketserver.ThreadingTCPServer(
            ("127.0.0.1", 0), _SocksProbe) as socks, ExitStack() as cleanup:
        threading.Thread(target=socks.serve_forever, daemon=True).start()
        cleanup.callback(socks.shutdown)
        root = Path(temp).resolve()
        staged, occupied = root / "staging", root / "existing"
        staged.mkdir()
        occupied.mkdir()
        identity = occupied.stat().st_ino
        try:
            _publish_package(staged, occupied)
        except FileExistsError:
            pass
        else:
            raise AssertionError("Package publication replaced an existing directory")
        assert occupied.stat().st_ino == identity and staged.is_dir()
        home = root / "home"
        env = isolated_env(home)
        exe = home / ".opencode" / "bin" / binary.name
        exe.parent.mkdir(parents=True)
        shutil.copy2(binary, exe)
        env.update(PATH=str(exe.parent) + os.pathsep + env["PATH"], PYTHONUTF8="1",
                   AGENT_TOOLCHAIN_SOCKS_HOST="127.0.0.1", AGENT_TOOLCHAIN_SOCKS_PORT=str(socks.server_address[1]))
        with patch.dict(os.environ, env, clear=True):
            # Exercise the installed payload and public command even when the
            # hosted runner is elevated. Ordinary-user ACLs have a separate CI.
            core = root / "installed" / "core"
            os.environ["AGENT_TOOLCHAIN_DATA_DIR"] = str(core.parent)
            bootstrap_core._copy_payload(ROOT, core, bootstrap_core.source_fingerprint(ROOT))
            bootstrap_core._publish_entrypoint(core)
            # Publish the bundled launchers using the installed core's identity.
            subprocess.run([sys.executable, "-B", "-c", INSTALL_LAUNCHERS], cwd=core, check=True)
            public = public_bin_dir()
            project, sibling = root / "project", root / "sibling"
            for d in (project, sibling):
                d.mkdir()
                subprocess.run(["git", "init", "-q", "--initial-branch=sample-branch"], cwd=d, check=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-q", "--allow-empty", "-m", d.name], cwd=d, check=True)
            (project / "AGENTS.md").write_bytes(b"User instructions\n")
            config = Path(env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
            config.parent.mkdir(parents=True)
            check_advice(config, project)
            _, receipt = location(project)
            args = ["--file", "sample.txt"]
            for stage, baseline in [("clean", {}), ("legacy", json.loads(LEGACY.read_bytes()))]:
                contents = json.dumps({**baseline, "provider": provider}).encode()
                config.write_bytes(contents)
                if stage == "clean":
                    from setup_model_catalog import _query
                    assert "fixture/fixture" in _query(), "verified model list missing fixture"
                sample = project / "sample.txt"
                sample.write_bytes(b"sample\n")
                with private_server(binary, project, env) as api:
                    wait_for_agent(api, project, stage)
                    run_task(api, project, stage)
                sample.write_bytes(b"sample\n")
                before = cli(project, "preview", *args)
                token = re.search(r"--accept ([0-9a-f]{64})", before)[1]
                assert json.loads(cli(project, "status", "--json")) == {
                    "schema": 1, "mode": "status", "enabled": False}
                failed = cli(project, "preview", "--file", "missing-private.txt", "--json", expected=2)
                assert json.loads(failed) == {"schema": 1, "mode": "preview", "error": "unverified"}
                raw = cli(project, "preview", *args, "--json")
                assert raw.isascii() and all(s not in raw for s in ("sample.txt", "--accept", token, "layers", "workspace"))
                report = json.loads(raw)
                assert not report["enabled"] and not report["check_always"] and len(report["cases"]) == 10
                assert report["cases"]["branch_status"] == {"before": "allow", "after": "ask"}
                assert "branch_status" in report["extra_asks"]
                assert re.search(r"git status --short --branch\s+разрешено\s+запрос", before)
                assert any("git status --short --branch" in line for line in before.splitlines()
                           if line.startswith("Дополнительные запросы при включении профиля"))
                assert report["unknown_cases"] == [
                    key for key, pair in report["cases"].items() if "unknown" in pair.values()
                ]
                assert all(report[k] is None for k in ("ui_cards", "human", "interruptions"))
                assert all(report["cases"][k]["after"] == "deny" for k in ("protected", "destructive"))
                if stage == "legacy":
                    assert report["cases"]["edit"] == {"before": "ask", "after": "allow"}
                    assert "edit" in report["new_allows"]
                assert not receipt.exists()
                if stage == "clean":
                    entry = public / ("opencode-proxied.exe" if os.name == "nt" else "opencode-proxied")
                    old = entry.with_name("old-launcher")
                    entry.rename(old)
                    cli(project, "enable", *args, "--accept", token, expected=2)
                    assert not receipt.exists()
                    old.rename(entry)
                cli(project, "enable", *args, "--accept", token)
                stamp = (receipt.read_bytes(), receipt.stat().st_mtime_ns)
                assert json.loads(cli(project, "status", "--json"))["enabled"] is True
                assert "включён" in cli(project, "enable", *args, "--accept", token)
                assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == stamp
                if stage == "legacy" and report["version"] == "2.4.6":
                    plan = git_plan(project)
                    assert plan["profile_enabled"] and not plan["git_read_confirmed"]
                    assert plan["cases"]["branch_status"]["current"] == "ask"
                    assert plan["cases"]["git_status"]["current"] == "allow"
                    assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == stamp
                assert "выключен" in cli(sibling, "status")
                name = "opencode" if stage == "clean" else "opencode-proxied"
                launcher = public / (name + (".exe" if os.name == "nt" else ""))
                proc = subprocess.run([str(launcher), "run",
                                       "--model", "fixture/fixture", "Exercise the project fixture"],
                                      cwd=project, capture_output=True, encoding="utf-8", errors="replace",
                                      timeout=120, stdin=subprocess.DEVNULL)
                if proc.returncode or sample.read_text() != "revised\n":
                    raise AssertionError((stage, proc.returncode, proc.stderr[-2500:], proc.stdout[-2000:]))
                receipt.write_bytes(b"concurrent user change")
                cli(project, "disable", expected=2)
                assert receipt.read_bytes() == b"concurrent user change"
                receipt.write_bytes(stamp[0])
                cli(project, "disable")
                cli(project, "disable")
                assert not receipt.exists() and config.read_bytes() == contents
                assert (project / "AGENTS.md").read_bytes() == b"User instructions\n"
                assert not (project / "opencode.json").exists()
                assert cli(project, "preview", *args) == before
            # Seed a prior approval separately from the workload measurement.
            with private_server(binary, project, env) as api:
                wait_for_agent(api, project, "legacy")
                session = api("/api/session", {"agent": "build", "location": {"directory": str(project)}})["data"]["id"]
                route = f"/api/session/{session}/permission"
                req = api(route, {"agent": "build", "action": "edit", "resources": ["sample.txt"],
                                  "save": ["sample.txt"]})["data"]
                assert req["effect"] == "ask"
                api(f"{route}/{req['id']}/reply", {"decision": "always"})
            assert re.search(r"Изменить строку в файле\s+разрешено\s+разрешено", cli(project, "preview", *args))
            version = subprocess.check_output([str(exe), "--version"], text=True).strip()
            if version.endswith("2.4.6"):
                probe = cli(project, "preview", *args, "--check-always")
                assert "--accept" not in probe and "Дополнительные запросы" in probe
                assert re.search(r"Изменить строку в файле\s+разрешено\s+разрешено\s+разрешено", probe)
                assert re.search(r"git status --short --branch\s+разрешено\s+запрос\s+запрос", probe)
                report = json.loads(cli(project, "preview", *args, "--check-always", "--json"))
                assert len(report["profile_only"]) == 10 and report["profile_only"]["branch_status"] == "ask"
                assert "branch_status" in report["profile_extra_asks"] and not report["limit_extra_asks"]
                assert not report["unknown_cases"] and "sample.txt" not in json.dumps(report)
                assert report["check_always"] and "branch_status" in report["extra_asks"]
                assert len(report["cases"]) == 10 and report["cases"]["edit"]["before"] == "allow"
                assert not receipt.exists()
                assert config.read_bytes() == contents
                assert re.search(r"Изменить строку в файле\s+разрешено\s+разрешено", cli(project, "preview", *args))
            else:
                cli(project, "preview", *args, "--check-always", expected=2)
            cli(project, "enable", *args, "--accept", token, expected=2)
            assert not receipt.exists()
            check_git_preview(project, sibling, config, provider, core, version)
            check_revision_plan(project, config, provider, version)
            from revision_delivery_ci import exercise
            exercise(cli, root / "revision-session", config, provider, version, public)
            local = project / "opencode.json"
            local.write_text(json.dumps({"agents": {"build": {"permissions": [
                {"action": "edit", "resource": "sample.txt", "effect": "deny"}]}}}), encoding="utf-8")
            output = cli(project, "preview", *args)
            assert re.search(r"Изменить строку в файле\s+запрещено\s+запрещено", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    main(parser.parse_args().binary.resolve(strict=True))
