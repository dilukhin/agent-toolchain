"""Two local commits, one installed tool and a scripted loopback model, no network Git."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

from opencode_v2_fixture_task import CALLS, REVISION_RESULTS
from run_opencode_v2_permissions import LEGACY
from project_profile_launch import for_launch, revision_location
from setup_inventory import guarded_opencode_target
from setup_project_git import revision_commands
from setup_project_preview import server, layers
from setup_workspace_trust import _change, REGISTRY_NAME
from toolchain_state import canonical_state_dir
import proxy_tools


def invoke(api, root, inputs, expected):
    session = api("/api/session", {"agent": "build", "model": {"providerID": "fixture", "id": "fixture"},
                                  "location": {"directory": str(root)}})["data"]["id"]
    route = f"/api/session/{session}"
    before = CALLS[:]
    try:
        CALLS[:] = [("git_revision", inputs)]
        api(route + "/prompt", {"text": "Сверь локальные ревизии испытательной копии."})
        end = time.monotonic() + 40
        while time.monotonic() < end:
            assert not api(route + "/permission")["data"], "unexpected permission prompt"
            messages = api(route + "/message?order=asc")["data"]
            if any(m["type"] == "idle" for m in messages):
                break
            time.sleep(.1)
        else:
            raise AssertionError("revision timeout")
        tools = [p for m in messages if m["type"] == "assistant" for p in m["content"] if p["type"] == "tool"]
        assert len(tools) == 1 and tools[0]["name"] == "git_revision"
        result = tools[0]["state"]
        if expected is None:
            assert result["status"] == "error"
        else:
            assert result["status"] == "completed", result["status"]
            output = "\n".join(item.get("text", "") for item in result["content"])
            assert output.splitlines() == expected
    finally:
        CALLS[:] = before
        api(route, method="DELETE")


def exercise(cli, parent, config, provider, version, public):
    parent.mkdir()
    target = parent / "repo"
    target.mkdir()
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=target, text=True, timeout=15).strip()
    git("init", "-q", "--initial-branch=main")
    for title in ("first", "second"):
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--allow-empty", "-m", title)
        if title == "first":
            remote = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", remote)
    oid = git("rev-parse", "HEAD")
    assert remote != oid
    state = canonical_state_dir()
    registry = state / REGISTRY_NAME
    before = config.read_bytes()
    args = ("--repository", target.name)
    preview = ("revision-preview", *args)
    enabled = ("revision-enable", *args)
    assert json.loads(cli(parent, "revision-status", "--json"))["status"] == "disabled"
    assert _change(state, "add", str(target), ["git_read"])
    try:
        if not version.endswith("2.4.6"):
            cli(parent, *preview, "--json", expected=2)
            assert not revision_location(parent).exists()
            return
        rules = json.loads(LEGACY.read_bytes())
        rules["permission"]["git_revision"] = dict.fromkeys(("refs", "verify"), "allow")
        commands = revision_commands(target.name, oid)
        rules["permission"]["bash"].update(dict.fromkeys(commands.values(), "allow"))
        rules["permission"]["bash"][commands["refs"]] = "deny"
        config.write_bytes(json.dumps({**rules, "provider": provider}).encode())
        denied = json.loads(cli(parent, *preview, "--json"))
        assert not denied["eligible"] and denied["permissions"]["refs"] == "deny"
        rules["permission"]["bash"][commands["refs"]] = "allow"
        expected = json.dumps({**rules, "provider": provider}).encode()
        config.write_bytes(expected)
        saved = registry.read_bytes()
        offer = cli(parent, *preview)
        digest = re.search("--accept ([a-f0-9]{64})", offer)[1]
        cli(parent, *enabled, "--accept", digest)
        status = json.loads(cli(parent, "revision-status", "--json"))
        assert status["eligible"] and status["status"] == "registered"
        marker = revision_location(parent) / "activation.json"
        activation = marker.read_bytes()
        cli(parent, *enabled, "--accept", digest)
        cli(parent, *enabled, "--accept", "invalid", expected=2)
        rules["permission"]["bash"][commands["refs"]] = "deny"
        config.write_bytes(json.dumps({**rules, "provider": provider}).encode())
        assert json.loads(cli(parent, "revision-status", "--json"))["status"] == "blocked"
        cli(parent, *enabled, "--accept", digest, expected=2)
        config.write_bytes(expected)
        assert activation == marker.read_bytes()
        assert registry.read_bytes() == saved and config.read_bytes() == expected
        with proxy_tools.project_probe_environment() as env:
            _, command = guarded_opencode_target()
            assert for_launch(env, [str(target)], version, verified=True) is env
            overlay = for_launch(env, [str(parent)], version, verified=True)
            with server(command, parent, overlay) as api:
                stamp = layers(api, True)
                for _ in range(2):
                    invoke(api, parent, {"mode": "refs"}, [oid, remote])
                    invoke(api, parent, {"mode": "verify", "oid": oid}, [oid])
                strict = target / "opencode.json"
                strict.write_text('{"permission":{"bash":"deny"}}', encoding="utf-8")
                invoke(api, parent, {"mode": "refs"}, None)
                strict.unlink()
                assert layers(api, True) == stamp
        # Public executable, actual bundled copy of the launcher. No local server reuse.
        original = CALLS[:]
        try:
            CALLS[:] = [("git_revision", {"mode": "refs"})]
            REVISION_RESULTS.clear()
            launcher = public / ("opencode-proxied.exe" if os.name == "nt" else "opencode-proxied")
            proc = subprocess.run([str(launcher), "run", "--model", "fixture/fixture", "Сверь ревизии"],
                                  cwd=parent, capture_output=True, timeout=100, stdin=subprocess.DEVNULL)
            assert proc.returncode == 0, proc.returncode
            assert len(REVISION_RESULTS) == 1
            reply = REVISION_RESULTS[0]
            assert oid in reply and remote in reply and reply.index(oid) < reply.index(remote)
        finally:
            CALLS[:] = original
        with proxy_tools.project_probe_environment() as env:
            overlay = for_launch(env, [str(parent)], version, verified=True)
            with server(command, parent, overlay) as api:
                layers(api, True)
                assert _change(state, "remove", str(target))
                invoke(api, parent, {"mode": "refs"}, None)
                cli(parent, "revision-disable")
                assert not marker.exists()
                assert _change(state, "add", str(target), ["git_read"])
                invoke(api, parent, {"mode": "refs"}, None)
            assert for_launch(env, [str(parent)], version, verified=True) is env
        cli(parent, "revision-disable")
        assert config.read_bytes() == expected and registry.read_bytes() == saved
        print("REVISION_DELIVERY verified=4 prompts=0 stricter_child=blocked revoked=blocked disabled=blocked ui=unknown", flush=True)
    finally:
        _change(state, "remove", str(target))
        config.write_bytes(before)
