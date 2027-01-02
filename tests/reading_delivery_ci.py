"""Read the actual advice sent by OpenCode to an offline scripted build model."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from opencode_v2_fixture_task import CALLS, local_model
from run_opencode_v2_permissions import isolated_env, private_server, wait_for_agent

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import setup_lib as lib


def attempt(api, root, name, args):
    session = api("/api/session", {"agent": "build", "model": {"providerID": "fixture", "id": "fixture"},
                                  "location": {"directory": str(root)}})["data"]["id"]
    route = "/api/session/" + session
    CALLS[:] = [(name, args)]
    api(route + "/prompt", {"text": "Проверь данные учебного проекта."})
    stop = time.monotonic() + 40
    while time.monotonic() < stop:
        assert not api(route + "/permission")["data"], "unexpected permission prompt on clean fixture"
        messages = api(route + "/message?order=asc")["data"]
        idle = [m for m in messages if m["type"] == "idle"]
        if idle:
            assert len(idle) == 1 and idle[0]["outcome"] == "succeeded"
            part, = [p for m in messages if m["type"] == "assistant" for p in m["content"] if p["type"] == "tool"]
            state = part["state"]
            assert part["name"] == name and state["input"] == args and state["status"] == "completed"
            return "".join(p["text"] for p in state["content"]).strip().splitlines()
        time.sleep(.1)
    raise TimeoutError(name)


def run(binary, temp):
    env = isolated_env(temp / "home")
    root = temp / "project"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=root, env=env, check=True)
    sample, other = root / "sample.txt", root / "other.txt"
    data = b"first\nR2Needle\nlast\n"
    sample.write_bytes(data)
    other.write_bytes(b"other\n")
    config = Path(env["XDG_CONFIG_HOME"]) / "opencode"
    config.mkdir()
    advice = config / "AGENTS.md"
    manifest = {"managed_files": {}}
    def apply():
        lib.reconcile_agents_file(destination=advice, template_data=b"# fixture\n", source_label="fixture",
            manifest=manifest, reporter=lib.Reporter(), check=False, force=False, state_dir=temp / "state")
    observed = []
    with local_model(observed_choices=observed) as provider:
        settings = config / "opencode.json"
        settings.write_bytes(json.dumps({"provider": provider}).encode())
        for stage in ("initial", "updated", "repeat", "override"):
            if stage == "override":
                with advice.open("ab") as out:
                    out.write("\n## Выбор инструмента чтения\nПравила владельца.\n".encode())
            if stage != "initial":
                apply()
            if stage == "updated":
                installed = advice.read_bytes()
            if stage == "repeat":
                assert advice.read_bytes() == installed
            observed.clear()
            with private_server(binary, root, env) as api:
                wait_for_agent(api, root, "clean")
                listing = attempt(api, root, "glob", {"pattern": "*.txt"})
                assert sorted(map(Path, listing)) == sorted([sample, other])
                lines = attempt(api, root, "read", {"path": "sample.txt"})
                assert lines[0] in {f"Read file {p}, lines 1-3" for p in (sample, "sample.txt")}
                assert lines[1:] == ["1: first", "2: R2Needle", "3: last"]
                found = attempt(api, root, "grep", {"pattern": "R2Needle", "path": "sample.txt"})
                assert found == ["Found 1 matches", f"{sample}:", "  Line 2: R2Needle"]
            assert sample.read_bytes() == data and other.read_bytes() == b"other\n"
            expected = stage in ("updated", "repeat")
            assert observed == [(expected, expected, stage == "override")] * 3, (stage, observed)
            print(f"READING_DELIVERY stage={stage} advice={expected} verified=3 prompts=0 ui=unknown", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True, type=Path)
    with tempfile.TemporaryDirectory() as tmp:
        run(parser.parse_args().binary.resolve(strict=True), Path(tmp).resolve())
