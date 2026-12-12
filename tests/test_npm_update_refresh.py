"""The explicit update check and setup must agree on npm metadata limits."""
from argparse import Namespace
from contextlib import redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import setup_external_updates as updates
from setup_inventory import ExternalCliInventory, ExternalCliInstance, ExternalCliSpec
import toolchainctl


def installed(name, package, version):
    active = ExternalCliInstance(Path(name), Path(name), version, "npm", "fixture", package, "user", True)
    return ExternalCliInventory(ExternalCliSpec(name, name), (active,), active, False, None)


class RefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "updates.json"
        self.items = {
            "opencode": installed("opencode", "@opencode/cli", "2.4.6"),
            "codex": installed("codex", "@openai/codex", "codex-cli 0.172.0"),
        }
        inventory = patch.object(updates, "common_external_cli_inventory", return_value=self.items)
        inventory.start()
        self.addCleanup(inventory.stop)

    def test_slow_loopback_registry_with_real_npm(self):
        versions = {"@opencode/cli": "2.5.1", "@openai/codex": "0.173.0"}

        class Registry(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                package = unquote(self.path.split("?")[0][1:]).lower()
                if package not in versions:
                    self.send_error(404)
                    return
                time.sleep(3.4)  # Longer than the old limit even without process startup.
                v = versions[package]
                body = json.dumps({"name": package, "dist-tags": {"latest": v},
                                   "versions": {v: {"name": package, "version": v}}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Registry) as registry:
            thread = threading.Thread(target=registry.serve_forever, daemon=True)
            thread.start()
            try:
                root = self.path.parent
                env = {k: v for k, v in os.environ.items() if k.upper() in {
                    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                }}
                env.update(HOME=str(root), USERPROFILE=str(root), npm_config_cache=str(root / "cache"),
                           npm_config_registry=f"http://127.0.0.1:{registry.server_port}",
                           npm_config_userconfig=str(root / "user.npmrc"),
                           npm_config_globalconfig=str(root / "global.npmrc"),
                           npm_config_update_notifier="false")
                with patch.dict(os.environ, env, clear=True):
                    result = updates.refresh(path=self.path)
            finally:
                registry.shutdown()
                thread.join()
        for name, item in self.items.items():
            record = result["tools"][name]
            self.assertEqual(record["status"], "ok", record)
            self.assertEqual(record["latest_version"], versions[item.active.package])

    def test_both_queries_overlap_and_use_bounded_settings_in_child_only(self):
        both = threading.Barrier(2)

        def run(cmd, *, env, timeout):
            self.assertEqual(cmd[1:], ["view", cmd[2], "version", "--json"])
            self.assertEqual(timeout, 30)
            self.assertEqual(env["npm_config_fetch_timeout"], "10000")
            self.assertEqual(env["npm_config_fetch_retries"], "1")
            self.assertNotIn("NPM_CONFIG_FETCH_RETRIES", env)
            both.wait(timeout=5)
            if cmd[2] == "@openai/codex":
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(cmd, 0, '"2.5.1"', "")

        with patch.dict(os.environ, {"NPM_CONFIG_FETCH_RETRIES": "5"}), patch.object(updates, "run", run):
            result = updates.refresh(path=self.path)["tools"]
            self.assertEqual(os.environ["NPM_CONFIG_FETCH_RETRIES"], "5")
        self.assertEqual(result["opencode"]["status"], "ok")
        self.assertEqual(result["codex"]["status"], "error")
        self.assertIn("30", result["codex"]["error"])

    def test_history_is_not_current_or_advice_and_is_bound_to_package_and_version(self):
        ok = subprocess.CompletedProcess([], 0, '"2.5.1"', "")
        with patch.object(updates, "run", return_value=ok):
            first = updates.refresh(path=self.path)["tools"]["opencode"]
        bad = subprocess.CompletedProcess([], 1, "", "ENOTFOUND https://private@example.invalid/")
        with patch.object(updates, "run", return_value=bad) as run:
            for _ in range(2):
                result = updates.refresh(path=self.path, timeout=2)["tools"]["opencode"]
                self.assertEqual(run.call_args.kwargs["timeout"], 2)
                self.assertEqual(result["status"], "error")
                self.assertIn("адрес", result["error"])
                self.assertNotIn("private", self.path.read_text())
                self.assertEqual(result["last_success"], {"latest_version": "2.5.1", "checked_at": first["checked_at"]})
                self.assertIsNone(result["latest_version"])
                self.assertIsNone(result["advice"])
                self.assertNotIn("2.5.1", updates.advisory(self.items["opencode"], result))
            before = self.path.read_bytes()
            with patch.object(toolchainctl, "cache_path", return_value=self.path), \
                    patch.object(updates, "cache_path", return_value=self.path), \
                    patch.object(toolchainctl, "common_external_cli_inventory") as inspect, \
                    redirect_stdout(io.StringIO()) as out:
                run.reset_mock()
                self.assertEqual(toolchainctl._updates_phase(Namespace(updates_command="show")), 0)
                run.assert_not_called()
                inspect.assert_not_called()
            self.assertIn("latest=unknown status=error", out.getvalue())
            self.assertIn("Последняя успешная проверка", out.getvalue())
            self.assertNotIn("private", out.getvalue())
            self.assertEqual(before, self.path.read_bytes())
            oc, cx = self.items.values()
            self.items["opencode"] = replace(oc, active=replace(oc.active, package="other"))
            self.items["codex"] = replace(cx, active=replace(cx.active, version="0.173.0"))
            for entry in updates.refresh(path=self.path)["tools"].values():
                self.assertNotIn("last_success", entry)

    def test_old_cache_never_echoes_npm_stderr(self):
        old = {"provider": "npm", "status": "error", "error": "private"}
        self.path.write_text(json.dumps({"schema": 1, "tools": {"codex": old}}))
        self.assertNotIn("private", str(updates.load_cache(self.path)))
        self.path.write_text("[]")
        self.assertEqual(updates.load_cache(self.path)["tools"], {})
