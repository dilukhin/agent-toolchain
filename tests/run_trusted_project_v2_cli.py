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
from unittest.mock import patch

from run_opencode_v2_permissions import isolated_env, LEGACY
from opencode_v2_fixture_task import local_model

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from project_profile_launch import location
from setup_manifest import empty_manifest, save_manifest
from test_proxy_public_integration import _SocksProbe
from toolchain_state import canonical_state_dir


def cli(project, *args, expected=0):
    result = subprocess.run([sys.executable, str(ROOT / "toolchainctl.py"), "project-profile", *args],
                            cwd=project, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", timeout=240)
    print(result.stdout, flush=True)
    if result.returncode != expected:
        raise AssertionError((args, result.returncode, result.stderr))
    return result.stdout


def main(binary):
    with tempfile.TemporaryDirectory() as temp, local_model() as provider, socketserver.ThreadingTCPServer(
            ("127.0.0.1", 0), _SocksProbe) as socks, ExitStack() as cleanup:
        threading.Thread(target=socks.serve_forever, daemon=True).start()
        cleanup.callback(socks.shutdown)
        root = Path(temp).resolve()
        home = root / "home"
        env = isolated_env(home)
        exe = home / ".opencode" / "bin" / binary.name
        exe.parent.mkdir(parents=True)
        shutil.copy2(binary, exe)
        env.update(PATH=str(exe.parent) + os.pathsep + env["PATH"], PYTHONUTF8="1",
                   AGENT_TOOLCHAIN_SOCKS_HOST="127.0.0.1", AGENT_TOOLCHAIN_SOCKS_PORT=str(socks.server_address[1]))
        with patch.dict(os.environ, env, clear=True):
            state = canonical_state_dir()
            state.mkdir(parents=True)
            save_manifest(state / "manifest.json", empty_manifest())
            project, sibling = root / "project", root / "sibling"
            for d in (project, sibling):
                d.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=d, check=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-q", "--allow-empty", "-m", d.name], cwd=d, check=True)
            (project / "AGENTS.md").write_bytes(b"User instructions\n")
            config = Path(env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
            config.parent.mkdir(parents=True)
            _, receipt = location(project)
            args = ["--file", "sample.txt"]
            for stage, baseline in [("clean", {}), ("legacy", json.loads(LEGACY.read_bytes()))]:
                contents = json.dumps({**baseline, "provider": provider}).encode()
                config.write_bytes(contents)
                sample = project / "sample.txt"
                sample.write_bytes(b"sample\n")
                before = cli(project, "preview", *args)
                token = re.search(r"--accept ([0-9a-f]{64})", before)[1]
                assert not receipt.exists()
                cli(project, "enable", *args, "--accept", token)
                stamp = (receipt.read_bytes(), receipt.stat().st_mtime_ns)
                assert "включён" in cli(project, "enable", *args, "--accept", token)
                assert (receipt.read_bytes(), receipt.stat().st_mtime_ns) == stamp
                assert "выключен" in cli(sibling, "status")
                proc = subprocess.run([sys.executable, str(ROOT / "proxy_tools.py"), "opencode", "run",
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
            local = project / "opencode.json"
            local.write_text(json.dumps({"agents": {"build": {"permissions": [
                {"action": "edit", "resource": "sample.txt", "effect": "deny"}]}}}), encoding="utf-8")
            output = cli(project, "preview", *args)
            assert re.search(r"Изменить строку в файле\s+запрещено\s+запрещено", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    main(parser.parse_args().binary.resolve(strict=True))
