"""Испытание двух точных правил в одноразовой установке. Согласие владельца моделируется."""
import json
import re
import subprocess
import sys
import tempfile

from opencode_v2_fixture_task import CALLS, run_task
from run_opencode_v2_permissions import LEGACY, wait_for_agent
import proxy_tools
from project_profile_launch import location
from setup_inventory import guarded_opencode_target
from setup_project_git import COMMANDS, permissions, rule_shape
from setup_project_preview import decisions, layers, server
from setup_workspace_trust import _change, observe_workspace, WorkspaceTrustProvider


def build_rules(api):
    return next(row["permissions"] for row in api("/api/agent")["data"] if row["id"] == "build")


def exact_rules(root, consent, rules, original, limited):
    # Не угадываем источник ask по одному эффекту. Разбираем только известный
    # простой случай. Отдельное правило инструмента или неоднозначность исключают опыт.
    workspace = observe_workspace(str(root))
    if consent != (workspace, "build", ("short", "branch")):
        return []
    trust = WorkspaceTrustProvider().lookup(workspace)
    if not trust or "git_read" not in trust["scopes"]:
        return []
    if rule_shape(rules, original, limited) != "general_candidate":
        return []
    return [{"action": "git_status", "resource": mode, "effect": "allow"} for mode in COMMANDS]


def check_modes(api, root, *, enabled=True):
    session = api("/api/session", {"agent": "build", "location": {"directory": str(root)}})["data"]["id"]
    route = f"/api/session/{session}"
    try:
        for resource in ("short", "branch", "short --ignored", "all", "branch/sub"):
            reply = api(route + "/permission", {"action": "git_status", "agent": "build",
                                                 "resources": [resource], "save": []})["data"]
            assert reply["effect"] == ("allow" if enabled and resource in COMMANDS else "ask")
            if reply["effect"] == "ask":
                assert re.fullmatch(r"per_[a-zA-Z0-9_-]+", reply["id"])
                api(f"{route}/permission/{reply['id']}/reply", {"decision": "reject"})
        assert not api(route + "/permission")["data"]
    finally:
        api(route, method="DELETE")


def exercise_pair(api, root, *, active, repeated):
    sample = root / "sample.txt"
    original = sample.read_bytes()
    assert original == b"sample\n"
    saved = CALLS[2]
    counts = {}
    try:
        for mode, command in COMMANDS.items():
            CALLS[2] = ("git_status", {"mode": mode}) if active else ("shell", {"command": command})
            phase = "saved" if repeated else "first"
            stage = "scoped" if active else "plain"
            counts[mode] = run_task(api, root, f"{stage}-{phase}-{mode}", git_mode=mode,
                                    expected=[] if active or repeated else ["edit"])
            sample.write_bytes(original)
    finally:
        CALLS[2] = saved
        sample.write_bytes(original)
    return counts


def exercise_consent(core, parent, registry, config, provider, prepare, git_plan, seed, check_call):
    assert registry.parent.is_relative_to(parent / "home") and config.is_relative_to(parent / "home")
    root = parent / "consent"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "--initial-branch=sample-branch"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "fixture"], cwd=root, check=True)
    sample = root / "sample.txt"
    sample.write_bytes(b"sample\n")
    settings = json.loads(LEGACY.read_bytes())
    settings["permission"]["grep"] = "allow"
    assert "git_status" not in settings["permission"]
    previous, empty = config.read_bytes(), registry.read_bytes()
    fixture = json.dumps({**settings, "provider": provider}).encode()
    config.write_bytes(fixture)
    try:
        # Воспроизводим только наблюдаемые решения. Рабочие настройки не копируются.
        initial = git_plan(root, check_source=True)
        assert initial.pop("git_rule_shape") == "general_candidate"
        assert initial == git_plan(root)
        for effect in ("ask", "deny"):
            targeted = json.loads(fixture)
            targeted["permission"]["git_status"] = effect
            config.write_text(json.dumps(targeted), encoding="utf-8")
            probe = git_plan(root, check_source=True)
            assert probe["git_rule_shape"] == "tool_rule"
            assert all(row["permissions"] == effect for row in probe["git_checks"].values())
        config.write_bytes(fixture)
        print("Отдельные правила запроса и запрета git_status распознаны", flush=True)
        assert not initial["git_read_confirmed"] and not initial["profile_enabled"]
        assert initial["extra_asks"] == ["git_status", "branch_status"] and initial["new_allows"] == ["edit"]
        assert not initial["two_checks_ask"] and initial["restored_allows"] == initial["extra_asks"]
        for key, row in initial["cases"].items():
            current = ("ask" if key in ("edit", "outside", "compound") else
                       "deny" if key in ("protected", "destructive") else "allow")
            proposed = "ask" if key in initial["extra_asks"] else "allow" if key == "edit" else current
            assert row == {"current": current, "proposed": proposed}
        assert all(c["with_current_trust"] == "unavailable" for c in initial["git_checks"].values())
        print("Подтверждены десять исходных пар решений и отсутствие доверия", flush=True)
        with proxy_tools.project_probe_environment() as plain, tempfile.TemporaryDirectory(dir=parent) as package:
            assert not plain.get("OPENCODE_CONFIG_CONTENT")
            _, command = guarded_opencode_target()
            consent = (observe_workspace(str(root)), "build", ("short", "branch"))
            policies = [{"action": "experimental.permission.save", "resource": name, "effect": "deny"}
                        for name in ("git_status:*", "shell:git status*", "edit:*")]
            limited_env = {**plain, "OPENCODE_CONFIG_CONTENT": json.dumps({"policies": policies})}
            with server(command, root, plain) as api:
                wait_for_agent(api, root, "legacy")
                rules = build_rules(api)
                original, stamp = permissions(api, root)
            with server(command, root, limited_env) as api:
                limited, second = permissions(api, root)
                assert second == stamp
            assert not exact_rules(root, consent, rules, original, limited)
            assert _change(registry.parent, "add", str(root), ["git_read"])
            granted = registry.read_bytes()
            assert not exact_rules(root, None, rules, original, limited)
            assert not exact_rules(parent / "sibling", consent, rules, original, limited)
            assert not exact_rules(root, (consent[0], "plan", consent[2]), rules, original, limited)
            for effect in ("ask", "deny"):
                explicit = {"action": "git_status", "resource": "short", "effect": effect}
                assert not exact_rules(root, consent, [*rules, explicit], original, limited)
                changed = {**limited, "branch": {"shell": effect, "git_status": "ask"}}
                assert not exact_rules(root, consent, rules, original, changed)
                assert not exact_rules(root, consent, rules, changed, limited)
            additions = exact_rules(root, consent, rules, original, limited)
            assert len(additions) == 2, "Не подтверждён общий источник запроса"
            subprocess.run([sys.executable, "-I", "-B", "-S", "-c", prepare, str(core), str(root), package],
                           cwd=core, check=True, timeout=30)
            # Правила существуют только в дочернем процессе испытания.
            overlay = {**plain, "OPENCODE_CONFIG_CONTENT": json.dumps({
                "plugins": [{"package": package, "options": {"root": str(root), "agent": "build"}}],
                "policies": policies, "agents": {"build": {"permissions": additions}}})}
            for repeated in (False, True):
                if repeated:
                    with server(command, root, plain) as api:
                        layers(api, False)
                        seed(api, root, edit_only=True)
                before = git_plan(root)
                assert before["git_read_confirmed"] and before["extra_asks"] == initial["extra_asks"]
                assert all(c["with_current_trust"] == "ask" for c in before["git_checks"].values())
                with server(command, root, plain) as api:
                    observed, stamp = permissions(api, root)
                    assert observed == original and build_rules(api) == rules
                    saved = api("/api/permission/saved")["data"]
                    baseline = exercise_pair(api, root, active=False, repeated=repeated)
                    assert layers(api, False) == stamp
                with server(command, root, overlay) as api:
                    stamp = layers(api, True)
                    effective = build_rules(api)
                    assert [r for r in effective if r["action"] != "git_status"] == rules
                    assert [r for r in effective if r["action"] == "git_status"] == additions
                    check_modes(api, root)
                    # Одновременно открыт тот же проект. Второй сервер не получал
                    # разовых правил и имеет собственные состояние, историю и кэш.
                    with tempfile.TemporaryDirectory(dir=parent) as other:
                        separate = {**plain}
                        for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
                            folder = parent / other / name
                            folder.mkdir()
                            separate[name] = str(folder)
                        with server(command, root, separate) as peer:
                            wait_for_agent(peer, root, "legacy")
                            peer_stamp = layers(peer, False)
                            assert build_rules(peer) == rules
                            check_modes(peer, root, enabled=False)
                            check_modes(api, root)
                            assert layers(peer, False) == peer_stamp
                            assert not peer("/api/permission/saved")["data"]
                            assert api("/api/permission/saved")["data"] == saved
                        check_modes(api, root)
                    print("Второй сервер сохранил оба запроса Git. Первый продолжил работу.", flush=True)
                    rows, _ = decisions(api, root, sample.name, candidate=True)
                    assert rows["git_status"] == rows["branch_status"] == rows["compound"] == "ask"
                    assert rows["protected"] == rows["destructive"] == "deny" and rows["outside"] == "ask"
                    candidate = exercise_pair(api, root, active=True, repeated=repeated)
                    assert layers(api, True) == stamp and api("/api/permission/saved")["data"] == saved
                    assert registry.read_bytes() == granted
                    if repeated:
                        assert _change(registry.parent, "remove", str(root))
                        assert not exact_rules(root, consent, rules, original, limited)
                        for mode in COMMANDS:
                            check_call(api, root, mode, allowed=False)
                assert config.read_bytes() == fixture and not location(root)[1].exists()
                assert git_plan(root) == (before if not repeated else {
                    **before, "git_read_confirmed": False, "git_checks": initial["git_checks"]})
                for mode in COMMANDS:
                    assert candidate[mode] == 0 and baseline[mode] == int(not repeated)
                    print(json.dumps({"consent_trial": mode, "prior_edit": repeated, "tools": 5,
                                      "once_before": baseline[mode], "once_after": candidate[mode],
                                      "live_revoke_checked": repeated, "ui_cards": None,
                                      "owner_simulated": True, "deployment_authorized": False}), flush=True)
        assert registry.read_bytes() == empty
    finally:
        config.write_bytes(previous)
