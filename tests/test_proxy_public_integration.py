from __future__ import annotations

import json
import os
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import setup_manifest  # noqa: E402
from setup_lib import Reporter  # noqa: E402
import setup_managed_tools  # noqa: E402
from setup_managed_tools import reconcile_builtin_tool  # noqa: E402
from setup_tools import HealthCheckSpec, ToolSpec  # noqa: E402


class _SocksProbe(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.recv(3)
        self.request.sendall(b"\x05\x00")


class PublicProxyIntegrationTests(unittest.TestCase):
    def test_builtin_payload_is_content_addressed_and_check_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-builtin-e2e-") as td:
            old_data, old_bin = os.environ.get("AGENT_TOOLCHAIN_DATA_DIR"), os.environ.get("AGENT_TOOLCHAIN_BIN_DIR")
            os.environ["AGENT_TOOLCHAIN_DATA_DIR"], os.environ["AGENT_TOOLCHAIN_BIN_DIR"] = str(Path(td) / "data"), str(Path(td) / "bin")
            try:
                spec = ToolSpec(
                    name="proxy-tools", source="builtin", runtime="python-builtin",
                    update_policy="bundled-with-setup", entrypoints=("opencode-proxied", "codex-proxied"),
                    health_contract=(HealthCheckSpec(("opencode-proxied", "--health")), HealthCheckSpec(("codex-proxied", "--health"))),
                    platforms=("windows", "linux"), module="proxy_tools",
                )
                original = setup_managed_tools._builtin_payload(spec)
                payload_a = dict(original, **{"payload-version.txt": b"A"})
                payload_b = dict(original, **{"payload-version.txt": b"B"})
                manifest = setup_manifest.empty_manifest()
                with mock.patch.object(setup_managed_tools, "_builtin_payload", return_value=payload_a):
                    self.assertTrue(reconcile_builtin_tool(spec, Reporter(), check=False, manifest=manifest))
                    release_a = Path(manifest["managed_tools"]["proxy-tools"]["runtime_path"])
                    before = {path: path.read_bytes() for path in release_a.rglob("*") if path.is_file()}
                    self.assertFalse(reconcile_builtin_tool(spec, Reporter(), check=False, manifest=manifest))
                with mock.patch.object(setup_managed_tools, "_builtin_payload", return_value=payload_b):
                    self.assertTrue(reconcile_builtin_tool(spec, Reporter(), check=False, manifest=manifest))
                    release_b = Path(manifest["managed_tools"]["proxy-tools"]["runtime_path"])
                    self.assertNotEqual(release_a, release_b)
                    self.assertTrue(release_a.is_dir())
                    self.assertEqual({path: path.read_bytes() for path in release_a.rglob("*") if path.is_file()}, before)
                    snapshot = json.dumps(manifest, sort_keys=True)
                    check_report = Reporter()
                    self.assertFalse(reconcile_builtin_tool(spec, check_report, check=True, manifest=manifest))
                    self.assertEqual(json.dumps(manifest, sort_keys=True), snapshot)

                    tampered_target = release_b / "proxy_tools.py"
                    tampered = tampered_target.read_bytes() + b"\n# tampered\n"
                    tampered_target.write_bytes(tampered)
                    tamper_report = Reporter()
                    self.assertFalse(reconcile_builtin_tool(spec, tamper_report, check=True, manifest=manifest))
                    self.assertTrue(tamper_report.has_conflict)
                    self.assertEqual(tampered_target.read_bytes(), tampered)

                    tampered_target.write_bytes(payload_b["proxy_tools.py"])
                    if os.name != "nt":
                        executable = release_b / "opencode-proxied.py"
                        executable.chmod(executable.stat().st_mode & ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
                        mode_report = Reporter()
                        self.assertFalse(reconcile_builtin_tool(spec, mode_report, check=True, manifest=manifest))
                        self.assertTrue(mode_report.has_conflict)
            finally:
                if old_data is None: os.environ.pop("AGENT_TOOLCHAIN_DATA_DIR", None)
                else: os.environ["AGENT_TOOLCHAIN_DATA_DIR"] = old_data
                if old_bin is None: os.environ.pop("AGENT_TOOLCHAIN_BIN_DIR", None)
                else: os.environ["AGENT_TOOLCHAIN_BIN_DIR"] = old_bin

    def test_builtin_payload_identity_ignores_checkout_line_endings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-builtin-newlines-") as td:
            root = Path(td)
            files = ("proxy_tools.py", "setup_inventory.py", "setup_external_updates.py", "setup_lib.py",
                     "core_identity.py", "opencode_legacy.py", "opencode_winlock.py", "project_profile_launch.py",
                     "toolchain_state.py", "setup_workspace_trust.py", "workspace_trust_contract.py", "setup_manifest.py")
            for name in files:
                (root / name).write_bytes((f"# {name}\nprint('ok')\n").encode("utf-8"))
            spec = ToolSpec(
                name="proxy-tools", source="builtin", runtime="python-builtin",
                update_policy="bundled-with-setup", entrypoints=("opencode-proxied", "codex-proxied"),
                health_contract=(), platforms=("windows", "linux"), module="proxy_tools",
            )
            fake_module_path = root / "setup_managed_tools.py"
            with mock.patch.object(setup_managed_tools, "__file__", str(fake_module_path)):
                fingerprint_lf = setup_managed_tools._builtin_fingerprint(spec)
                payload_lf = setup_managed_tools._builtin_payload(spec)
                for name in files:
                    raw = (root / name).read_bytes().replace(b"\n", b"\r\n")
                    (root / name).write_bytes(raw)
                fingerprint_crlf = setup_managed_tools._builtin_fingerprint(spec)
                payload_crlf = setup_managed_tools._builtin_payload(spec)
            self.assertEqual(fingerprint_lf, fingerprint_crlf)
            self.assertEqual(payload_lf, payload_crlf)
            for name in files:
                self.assertNotIn(b"\r\n", payload_crlf[name])

    def test_windows_entrypoint_is_bom_free_and_legacy_bom_remains_owned(self) -> None:
        spec = ToolSpec(
            name="proxy-tools", source="builtin", runtime="python-builtin",
            update_policy="bundled-with-setup", entrypoints=("opencode-proxied",),
            health_contract=(), platforms=("windows", "linux"), module="proxy_tools",
        )
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-entrypoint-bom-") as td:
            root = Path(td)
            public = root / "opencode-proxied.cmd"
            target = root / "opencode-proxied.py"
            target.write_text("# target\n", encoding="utf-8")
            desired = setup_managed_tools._render_windows_entrypoint(spec, target)
            legacy = setup_managed_tools._render_windows_entrypoint(spec, target, legacy_bom=True)
            self.assertFalse(desired.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(desired.startswith(b"@REM agent-toolchain:managed-entrypoint:v1:proxy-tools\r\n"))
            self.assertTrue(legacy.startswith(b"\xef\xbb\xbf"))
            if os.name == "nt":
                previous = {
                    "entrypoints": {
                        "opencode-proxied": {
                            "public_path": str(public),
                            "target": str(target),
                        }
                    }
                }
                public.write_bytes(legacy)
                self.assertTrue(setup_managed_tools._current_entrypoint_is_owned(spec, "opencode-proxied", public, previous))
                self.assertFalse(setup_managed_tools._entrypoint_matches_desired(spec, public, target))
                public.write_bytes(desired)
                self.assertTrue(setup_managed_tools._entrypoint_matches_desired(spec, public, target))

    def test_public_entrypoints_are_real_processes_with_isolated_payload(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-toolchain-proxy-e2e-") as td:
            root = Path(td)
            data, bindir, fakebin = root / "data", root / "bin", root / "fakebin"
            result = root / "result.json"
            fakebin.mkdir()
            fake = (
                "import json, os, sys\n"
                "if sys.argv[1:] == ['--version']:\n"
                "    print(os.environ.get('FAKE_VERSION', 'fake-cli 1.0'))\n"
                "    raise SystemExit(0)\n"
                "json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'http': os.environ.get('HTTP_PROXY'), 'all': os.environ.get('ALL_PROXY')}, open(os.environ['FAKE_RESULT'], 'w'))\n"
                "raise SystemExit(int(os.environ.get('FAKE_EXIT', '37')))\n"
            )
            (fakebin / "fake.py").write_text(fake, encoding="utf-8")
            if os.name == "nt":
                for command in ("opencode", "codex"):
                    (fakebin / f"{command}.cmd").write_text(
                        f'@echo off\r\n@"{sys.executable}" "%~dp0fake.py" %*\r\n', encoding="utf-8"
                    )
            else:
                for command in ("opencode", "codex"):
                    target = fakebin / command
                    target.write_text(f"#!{sys.executable}\n{fake}", encoding="utf-8")
                    target.chmod(0o755)

            socks = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SocksProbe)
            thread = threading.Thread(target=socks.serve_forever, daemon=True)
            thread.start()
            old_env = os.environ.copy()
            try:
                cache = root / "routerai-status.json"
                cache.write_text(json.dumps({
                    "schema": 1, "fetched_at": time.time(),
                    "status": {"schema": 1, "_managed_notice": "test fixture"},
                }), encoding="utf-8")
                os.environ.update({
                    "AGENT_TOOLCHAIN_ROUTERAI_STATUS_CACHE": str(cache),
                    "PYTHONIOENCODING": "utf-8",
                    "AGENT_TOOLCHAIN_DATA_DIR": str(data),
                    "AGENT_TOOLCHAIN_BIN_DIR": str(bindir),
                    "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                    "AGENT_TOOLCHAIN_SOCKS_PORT": str(socks.server_address[1]),
                    "FAKE_RESULT": str(result),
                    "PATH": os.pathsep.join((str(bindir), str(fakebin), str(Path(sys.executable).parent), os.defpath)),
                })
                spec = ToolSpec(
                    name="proxy-tools", source="builtin", runtime="python-builtin",
                    update_policy="bundled-with-setup", entrypoints=("opencode-proxied", "codex-proxied"),
                    health_contract=(HealthCheckSpec(("opencode-proxied", "--health")), HealthCheckSpec(("codex-proxied", "--health"))),
                    platforms=("windows", "linux"), module="proxy_tools",
                )
                manifest = setup_manifest.empty_manifest()
                report = Reporter()
                self.assertTrue(reconcile_builtin_tool(spec, report, check=False, manifest=manifest))
                public_paths: list[Path] = []
                for command in ("opencode-proxied", "codex-proxied"):
                    public = bindir / (command + (".exe" if os.name == "nt" else ""))
                    public_paths.append(public)
                    if os.name == "nt":
                        self.assertFalse(public.read_bytes().startswith(b"\xef\xbb\xbf"))
                    child_version = subprocess.run([str(public), "--version"], cwd=root, env=os.environ, capture_output=True)
                    self.assertEqual(child_version.returncode, 0)
                    self.assertEqual(child_version.stdout.decode().strip(), "fake-cli 1.0")
                    self.assertEqual(child_version.stderr.decode().count(command + " 0.3.10."), 1)
                    wrapper_version = subprocess.run([str(public), "--wrapper-version"], cwd=root, env=os.environ, capture_output=True)
                    self.assertEqual(wrapper_version.returncode, 0)
                    self.assertTrue(wrapper_version.stdout.decode().startswith(command + " 0.3.10."))
                    self.assertEqual(wrapper_version.stderr, b"")
                    completed = subprocess.run([str(public), "--help", "--test"], cwd=root, env=os.environ, check=False)
                    self.assertEqual(completed.returncode, 37)
                    payload = json.loads(result.read_text(encoding="utf-8"))
                    self.assertEqual(payload["argv"], ["--help", "--test"])
                    self.assertEqual(payload["cwd"], str(root))
                    self.assertTrue(payload["http"].startswith("http://127.0.0.1:"))
                    self.assertTrue(payload["all"].startswith("socks5://127.0.0.1:"))
                    bridge = urlsplit(payload["http"])
                    self.assertIsNotNone(bridge.hostname)
                    self.assertIsNotNone(bridge.port)
                    with self.assertRaises(OSError):
                        socket.create_connection((bridge.hostname, bridge.port), timeout=0.25)
                    result.unlink()
                    self.assertEqual(subprocess.run([str(public), "--health"], cwd=root, env=os.environ).returncode, 0)
                    self.assertFalse(result.exists())

                # Two independent V2 launches must each use a private server and
                # retain the proxy only for the lifetime of their child process.
                os.environ["FAKE_VERSION"] = "opencode v2.0.22"
                public = public_paths[0]
                for args in ([], ["-s", "ses_fixture"]):
                    completed = subprocess.run([str(public), *args], cwd=root, env=os.environ, capture_output=True)
                    self.assertEqual(completed.returncode, 37, completed.stderr)
                    payload = json.loads(result.read_text(encoding="utf-8"))
                    self.assertEqual(payload["argv"], ["--standalone", *args])
                    bridge = urlsplit(payload["http"])
                    with self.assertRaises(OSError):
                        socket.create_connection((bridge.hostname, bridge.port), timeout=0.25)
                # The child may have switched sessions. Its final banner supplies
                # the ID, so the wrapper must never replay the incoming -s value.
                os.environ["FAKE_EXIT"] = "0"
                for cmd, args, expect_hint in (
                    (public, ["-s", "ses_initial"], True),
                    (public, ["--standalone", "-c"], True),
                    (public, ["--server", "http://localhost:4096", "-c"], False),
                    (public, ["machine", "list"], False),
                    (public, ["login"], False),
                    (public, ["--version"], False),
                    (public, ["--help"], False),
                    (public_paths[1], [], False),
                ):
                    with self.subTest(cmd=cmd, args=args):
                        done = subprocess.run([str(cmd), *args], cwd=root, env=os.environ, capture_output=True)
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertEqual(b"Continue" in done.stderr, expect_hint)
                        self.assertNotIn(b"Continue", done.stdout)
                        self.assertNotIn(b"ses_initial", done.stderr)
                os.environ.pop("FAKE_EXIT")
                os.environ.pop("FAKE_VERSION")

                interactive = subprocess.run([str(public_paths[1]), "-m", "gpt-test"], cwd=root, env=os.environ, check=False)
                self.assertEqual(interactive.returncode, 37)
                self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["argv"], ["--no-daemon", "-m", "gpt-test"])

                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unavailable:
                    unavailable.bind(("127.0.0.1", 0))
                    os.environ["AGENT_TOOLCHAIN_SOCKS_PORT"] = str(unavailable.getsockname()[1])
                    for public in public_paths:
                        result.unlink(missing_ok=True)
                        completed = subprocess.run([str(public), "--missing-socks"], cwd=root, env=os.environ, check=False, capture_output=True)
                        self.assertEqual(completed.returncode, 78)
                        self.assertEqual(completed.stdout, b"")
                        self.assertEqual(completed.stderr.decode().count(public.stem + " 0.3.10."), 1)
                        self.assertFalse(result.exists())
            finally:
                os.environ.clear()
                os.environ.update(old_env)
                socks.shutdown()
                socks.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
