from __future__ import annotations

import contextlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from setup_external_updates import _latest, cache_fresh, load_cache, refresh  # noqa: E402
from setup_inventory import ExecutableInstance, ExternalCliSpec, external_cli_inventory  # noqa: E402
import proxy_tools  # noqa: E402


class ExternalInventoryTests(unittest.TestCase):
    def test_inventory_marks_active_shadowed_and_provider_conflict(self) -> None:
        with mock.patch("setup_inventory.executable_inventory", return_value=[
            ExecutableInstance(Path("C:/ProgramData/chocolatey/bin/opencode.exe"), "1.0", "choco", True),
            ExecutableInstance(Path("C:/Users/Dima/AppData/Roaming/npm/opencode.cmd"), "2.0", "npm", False),
        ]):
            inventory = external_cli_inventory(ExternalCliSpec("opencode"))
        self.assertEqual(inventory.active.version, "1.0")
        self.assertTrue(inventory.conflict)
        self.assertIsNone(inventory.update_advice)
        self.assertEqual(len(inventory.instances), 2)


class UpdateCacheTests(unittest.TestCase):
    def test_malformed_and_stale_cache_are_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "updates.json"
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(load_cache(path), {"schema": 1, "tools": {}})
            self.assertFalse(cache_fresh({"checked_at": "bad"}))
            self.assertTrue(cache_fresh({"checked_at": 0}, now=0, ttl=1))

    def test_refresh_writes_atomic_schema_without_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "updates.json"
            fake = {"opencode": mock.Mock(active=None), "codex": mock.Mock(active=None)}
            with mock.patch("setup_external_updates.common_external_cli_inventory", return_value=fake):
                result = refresh(path=path)
            self.assertEqual(result["schema"], 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["schema"], 1)

    def test_provider_versions_use_bounded_payloads(self) -> None:
        npm_item = mock.Mock(active=mock.Mock(provider="npm", package="opencode-ai"), conflict=False)
        npm_item.spec.command = "opencode"
        with mock.patch("setup_external_updates.run", return_value=mock.Mock(returncode=0, stdout='"1.2.3"', stderr="")):
            self.assertEqual(_latest(npm_item, 3), ("1.2.3", None))

        choco_item = mock.Mock(active=mock.Mock(provider="chocolatey"), conflict=False)
        choco_item.spec.command = "opencode"
        with mock.patch("setup_external_updates.shutil.which", return_value="choco"), mock.patch(
            "setup_external_updates.run",
            return_value=mock.Mock(returncode=0, stdout="opencode|1.18.23\n", stderr=""),
        ):
            self.assertEqual(_latest(choco_item, 3), ("1.18.23", None))

    def test_choco_search_exit_code_two_means_no_results(self) -> None:
        choco_item = mock.Mock(active=mock.Mock(provider="chocolatey", version="1.18.18"), conflict=False)
        choco_item.spec.command = "opencode"
        with mock.patch("setup_external_updates.shutil.which", return_value="choco"), mock.patch(
            "setup_external_updates.run",
            return_value=mock.Mock(returncode=2, stdout="", stderr=""),
        ):
            latest, error = _latest(choco_item, 3)
        self.assertIsNone(latest)
        self.assertIn("no results", error)

    def test_choco_search_success_without_requested_package_fails_closed(self) -> None:
        choco_item = mock.Mock(active=mock.Mock(provider="chocolatey", version="1.18.18"), conflict=False)
        choco_item.spec.command = "opencode"
        with mock.patch("setup_external_updates.shutil.which", return_value="choco"), mock.patch(
            "setup_external_updates.run",
            return_value=mock.Mock(returncode=0, stdout="other|2.0\n", stderr=""),
        ):
            latest, error = _latest(choco_item, 3)
        self.assertIsNone(latest)
        self.assertIn("no matching package row", error)


class ProxyLaunchTests(unittest.TestCase):
    def test_explicit_and_legacy_entries_refuse_verification_failure_without_fallback(self) -> None:
        for guarded, origin in ((False, None), (True, Path("/cached/node_modules/@opencode/cli/bin/opencode"))):
            with self.subTest(guarded=guarded), \
                 mock.patch("proxy_tools.guarded_opencode_target", side_effect=ValueError("damaged record")), \
                 mock.patch("proxy_tools.guarded_opencode_origin", side_effect=ValueError("damaged record")), \
                 mock.patch("proxy_tools.command_paths", return_value=[
                     Path("/other/node_modules/@opencode/cli/bin/opencode"),
                     Path("/another/opencode"),
                 ]), \
                 mock.patch("proxy_tools.run") as run, \
                 mock.patch("proxy_tools.subprocess.Popen") as popen:
                self.assertEqual(proxy_tools._launch_with_proxy(
                    "opencode", [], {}, guarded, None, origin,
                ), 78)
                run.assert_not_called()
                popen.assert_not_called()

    def test_verified_system_v2_launch_uses_direct_bin_without_write(self) -> None:
        target = Path("/usr/local/lib/node_modules/@opencode/cli/bin/opencode")
        child = mock.Mock()
        child.wait.return_value = 37
        with mock.patch("proxy_tools.guarded_opencode_target", return_value=(target, [str(target)])), \
             mock.patch("proxy_tools.run", return_value=mock.Mock(returncode=0, stdout="opencode v2.4.2", stderr="")), \
             mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
             mock.patch("proxy_tools._show_routerai_status"), \
             mock.patch("proxy_tools.subprocess.Popen", return_value=child) as popen:
            self.assertEqual(proxy_tools._launch_with_proxy("opencode", ["-s", "ses_test"], {}, False, None), 37)
        self.assertEqual(popen.call_args.args[0], [str(target), "--standalone", "-s", "ses_test"])

    def test_v2_interactive_launch_owns_server_lifetime_and_preserves_arguments(self) -> None:
        cases = [
            ("opencode", "opencode v2.0.22", [], ["--standalone"]),
            ("opencode", "2.0.22", ["-c"], ["--standalone", "-c"]),
            ("opencode", "v2.0.22", ["-s", "ses_test", "/project with spaces"],
             ["--standalone", "-s", "ses_test", "/project with spaces"]),
            ("opencode", "2.0.22", ["--prompt", "--server"], ["--standalone", "--prompt", "--server"]),
            ("opencode", "2.0.22", ["--", "run"], ["--standalone", "--", "run"]),
            ("opencode", "1.18.34", ["-c"], ["-c"]),
            ("opencode", None, [], []),
            ("codex", "codex-cli 0.160.0", [], ["--no-daemon"]),
            ("codex", "codex-cli 0.160.0", ["-m", "gpt-6-luna"], ["--no-daemon", "-m", "gpt-6-luna"]),
            ("codex", "codex-cli 0.160.0", ["-c", "model=\"gpt-6-luna\"", "Fix this"],
             ["--no-daemon", "-c", "model=\"gpt-6-luna\"", "Fix this"]),
            ("codex", "codex-cli 0.160.0", ["--", "exec"], ["--no-daemon", "--", "exec"]),
        ]
        unchanged = [
            ["--standalone", "-c"], ["--server", "http://localhost:4096"],
            ["--server=http://localhost:4096"], ["--no-standalone"],
            ["--help"], ["--version"], ["run", "hello"], ["serve"],
            ["service", "status"], ["--print-logs", "run", "hello"],
            ["--session", "session_id", "--server", "http://localhost:4096"],
        ]
        cases.extend(("opencode", "2.0.22", args, args) for args in unchanged)
        codex_unchanged = [
            ["exec", "hello"], ["-m", "gpt-6-luna", "exec", "hello"],
            ["app-server", "--stdio"], ["doctor", "--json"],
            ["--remote", "ws://127.0.0.1:4500"], ["--remote=unix://"],
            ["--no-daemon"], ["--help"], ["--version"],
        ]
        cases.extend(("codex", "codex-cli 0.160.0", args, args) for args in codex_unchanged)
        for command, version, args, expected in cases:
            with self.subTest(command=command, version=version, args=args):
                original = list(args)
                instance = mock.Mock(canonical_path=Path("/bin") / command, version=version)
                child = mock.Mock()
                child.wait.return_value = 37
                bridge = mock.Mock(address=("127.0.0.1", 12345))
                with mock.patch("proxy_tools.external_cli_inventory", return_value=mock.Mock(active=instance)), \
                     mock.patch("proxy_tools.guarded_opencode_target", return_value=(instance.canonical_path, [str(instance.canonical_path)])), \
                     mock.patch("proxy_tools.run", return_value=mock.Mock(returncode=0, stdout=version or "", stderr="")), \
                     mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
                     mock.patch("proxy_tools._show_routerai_status"), \
                     mock.patch("proxy_tools.socks5_preflight"), \
                     mock.patch("proxy_tools.HttpSocksBridge", return_value=bridge), \
                     mock.patch("proxy_tools.subprocess.Popen", return_value=child) as popen:
                    self.assertEqual(proxy_tools.launch(command, args), 37)
                self.assertEqual(popen.call_args.args[0], [str(instance.canonical_path), *expected])
                self.assertEqual(args, original)
                self.assertEqual(popen.call_args.kwargs["env"]["HTTPS_PROXY"], "http://127.0.0.1:12345")
                bridge.start.assert_called_once()
                bridge.close.assert_called_once()
                child.wait.assert_called_once()

    def test_bridge_errors_never_write_to_tui_and_unexpected_errors_go_to_log(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"AGENT_TOOLCHAIN_DATA_DIR": td}):
            bridge = proxy_tools.HttpSocksBridge()
            try:
                output = io.StringIO()
                with contextlib.redirect_stderr(output):
                    for error in (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError):
                        try:
                            raise error("peer disconnected")
                        except error:
                            bridge.server.handle_error(None, ("127.0.0.1", 12345))
                    try:
                        raise ValueError("unexpected bridge failure")
                    except ValueError:
                        bridge.server.handle_error(None, ("127.0.0.1", 12345))
                self.assertEqual(output.getvalue(), "")
                log = (Path(td) / "log" / "proxy-tools.log").read_text(encoding="utf-8")
                self.assertIn("unexpected bridge failure", log)
                self.assertNotIn("peer disconnected", log)
            finally:
                bridge.server.server_close()
                bridge.log.close()

    def test_unavailable_bridge_log_does_not_start_child(self) -> None:
        instance = mock.Mock(canonical_path=Path("/bin/opencode"))
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "log").write_text("not a directory", encoding="utf-8")
            with mock.patch.dict("os.environ", {"AGENT_TOOLCHAIN_DATA_DIR": td}), \
                 mock.patch("proxy_tools.external_cli_inventory", return_value=mock.Mock(active=instance)), \
                 mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
                 mock.patch("proxy_tools._show_routerai_status"), \
                 mock.patch("proxy_tools.socks5_preflight"), \
                 mock.patch("proxy_tools.subprocess.Popen") as popen:
                self.assertEqual(proxy_tools.launch("opencode", []), 78)
            popen.assert_not_called()

    def test_live_bridge_error_is_logged_without_terminal_output(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"AGENT_TOOLCHAIN_DATA_DIR": td}):
            bridge = proxy_tools.HttpSocksBridge()
            upstream, peer = socket.socketpair()
            reported = threading.Event()
            original = bridge.server.handle_error

            def handle_error(request, address):
                try:
                    original(request, address)
                finally:
                    reported.set()

            try:
                output = io.StringIO()
                with contextlib.redirect_stderr(output), \
                     mock.patch.object(bridge.server, "handle_error", side_effect=handle_error), \
                     mock.patch("proxy_tools._socks_connect", return_value=upstream), \
                     mock.patch("proxy_tools._relay", side_effect=ValueError("live bridge failure")):
                    bridge.start()
                    with socket.create_connection(bridge.address, timeout=2) as client:
                        client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
                        self.assertIn(b"200 Connection Established", client.recv(1024))
                    self.assertTrue(reported.wait(2), "bridge did not handle the exception")
                self.assertEqual(output.getvalue(), "")
                self.assertIn("live bridge failure", (Path(td) / "log" / "proxy-tools.log").read_text(encoding="utf-8"))
            finally:
                bridge.close()
                peer.close()

    def test_preflight_requires_no_auth_handshake(self) -> None:
        class FakeSocket:
            def __init__(self):
                self.sent = b""
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def sendall(self, data): self.sent += data
            def recv(self, size): return b"\x05\x00"

        fake = FakeSocket()
        with mock.patch("proxy_tools.socket.create_connection", return_value=fake):
            proxy_tools.socks5_preflight()
        self.assertEqual(fake.sent, b"\x05\x01\x00")

    def test_missing_socks_does_not_start_child_or_tunnelctl(self) -> None:
        instance = mock.Mock(canonical_path=Path("/bin/opencode"))
        inventory = mock.Mock(active=instance)
        with mock.patch("proxy_tools.external_cli_inventory", return_value=inventory), \
             mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
             mock.patch("proxy_tools._show_routerai_status"), \
             mock.patch("proxy_tools.socks5_preflight", side_effect=OSError("missing")), \
             mock.patch("proxy_tools.subprocess.Popen") as popen:
            self.assertNotEqual(proxy_tools.launch("opencode", ["--help"]), 0)
        self.assertFalse(any(call.args and call.args[0][0] == str(instance.canonical_path) for call in popen.call_args_list))

    def test_routerai_status_failure_never_blocks_launch_path(self) -> None:
        with mock.patch("proxy_tools.get_routerai_status", side_effect=RuntimeError("boom")):
            proxy_tools._show_routerai_status()

    def test_health_is_exact_and_help_is_forwarded(self) -> None:
        with mock.patch("proxy_tools.launch", return_value=37) as launch:
            self.assertEqual(proxy_tools.main(["opencode", "--health"]), 0)
            self.assertEqual(proxy_tools.main(["opencode", "--help"]), 37)
            launch.assert_called_once_with("opencode", ["--help"])

    def test_socks_reply_parser_reads_ipv4_and_domain_sequentially(self) -> None:
        class ReplySocket:
            def __init__(self, reply): self.reply, self.sent = reply, b""
            def sendall(self, data): self.sent += data
            def recv(self, size):
                data, self.reply = self.reply[:size], self.reply[size:]
                return data
            def settimeout(self, value): pass
            def close(self): pass

        for reply in (b"\x05\x00\x00\x01\x7f\x00\x00\x01\x1f\x90", b"\x05\x00\x00\x03\x03abc\x1f\x90"):
            sock = ReplySocket(b"\x05\x00" + reply)
            with mock.patch("proxy_tools.socket.create_connection", return_value=sock):
                result = proxy_tools._socks_connect("example.test", 443)
            self.assertIs(result, sock)


if __name__ == "__main__":
    unittest.main()
