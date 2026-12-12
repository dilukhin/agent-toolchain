from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap_core
import setup_profiles as profiles
import toolchainctl


class InstallationProfiles(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((profiles.ROOT / "config_data.json").read_text(encoding="utf-8"))

    def test_generic_and_author_do_not_mutate_registry(self):
        original = json.dumps(self.config)
        generic = profiles.compose(self.config, "generic", {}, {})
        self.assertFalse(any(generic.values()))
        author = profiles.compose(self.config, "dilukhin", {}, {})
        self.assertEqual(author["tools"], sorted(self.config["managed_environment"]["tools"]))
        self.assertEqual(author["routerai_models"], sorted(self.config["models"]))
        self.assertEqual(author["model"], self.config["config_defaults"]["model"])
        self.assertIn("ssh-relay", author["tool_skills"])
        self.assertEqual(author["socks"], ("127.0.0.1", 1080))
        self.assertEqual(json.dumps(self.config), original)
        self.assertIn("setup_profiles.py", bootstrap_core.REQUIRED_FILES)
        self.assertIn("setup_profiles.py", toolchainctl._CORE_REQUIRED_FILES)

    def test_local_replacement_never_retains_disabled_skills_or_models(self):
        local = {"tools": ["tunnelctl"], "routerai_models": []}
        effective = profiles.compose(self.config, "dilukhin", local, {})
        self.assertEqual(effective["tools"], ["tunnelctl"])
        self.assertFalse(effective["tool_skills"])
        self.assertFalse(effective["routerai_models"])
        self.assertIsNone(effective["socks"])
        self.assertEqual(profiles.compose(self.config, "dilukhin", {"tools": []}, {})["tools"], [])

    def test_partial_profile_and_local_override(self):
        choice = next(iter(self.config["models"]))
        profile = {"tools": ["ssh_relay"], "routerai_models": [choice], "model": "routerai/" + choice}
        self.assertEqual(profiles.compose(self.config, profile, {}, {})["tool_skills"], ["ssh-relay"])
        with self.assertRaises(profiles.ProfileError):
            profiles.compose(self.config, profile, {"routerai_models": []}, {})
        local = {"routerai_models": [], "model": self.config["config_defaults"]["small_model"]}
        self.assertEqual(profiles.compose(self.config, profile, local, {})["model"], local["model"])

    def test_socks_overrides_and_invalid_endpoints(self):
        policy = {"tools": ["proxy-tools"]}
        local = {"socks": {"host": "localhost", "port": 1081}}
        env = {"AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.2", "AGENT_TOOLCHAIN_SOCKS_PORT": "1082"}
        self.assertEqual(profiles.compose(self.config, policy, local, {})["socks"], ("localhost", 1081))
        self.assertEqual(profiles.compose(self.config, policy, local, env)["socks"], ("127.0.0.2", 1082))
        for bad in ({}, {"socks": {}}, {"socks": {"host": "host", "port": True}},
                    {"socks": {"host": "name@host", "port": 1080}},
                    {"socks": {"host": "999.0.0.1", "port": 1080}}):
            with self.assertRaises(profiles.ProfileError):
                profiles.compose(self.config, policy, bad, {})
        with self.assertRaises(profiles.ProfileError):
            profiles.compose(self.config, policy, {"socks": {"host": "localhost", "port": False}}, env)
        with self.assertRaises(profiles.ProfileError):
            profiles.compose(self.config, "generic", local, {})
        with self.assertRaises(profiles.ProfileError):
            profiles.compose(self.config, policy, local, {"AGENT_TOOLCHAIN_SOCKS_PORT": "65536"})

    def test_invalid_selection_not_masked_by_local_config(self):
        for bad in ({"tools": ["unknown"]}, {"tools": ["ssh_relay"] * 2}, {"tools": [None]},
                    {"tools": "ssh_relay"}, {"routerai_models": ["unknown"]}, {"model": "unknown"}):
            with self.assertRaises(profiles.ProfileError):
                profiles.compose(self.config, bad, {"tools": [], "routerai_models": []}, {})

    def test_cli_no_state_no_network_no_secret_echo(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plan, local = root / "plan.json", root / "local.json"
            plan.write_text('{"schema":1,"tools":["ssh_relay","agent-safe"]}', encoding="utf-8")
            local.write_text('{"schema":1,"tools":["ssh_relay"]}', encoding="utf-8")
            argv = ["profile", "check", "--file", str(plan), "--local-config", str(local)]
            def invoke():
                out, err = io.StringIO(), io.StringIO()
                before = {p: p.read_bytes() for p in root.iterdir()}
                with mock.patch.dict(os.environ, {"AGENT_TOOLCHAIN_STATE_DIR": str(root / "state")}), \
                        mock.patch.object(toolchainctl, "prepare_state", side_effect=AssertionError), \
                        mock.patch("socket.getaddrinfo", side_effect=AssertionError), \
                        mock.patch("subprocess.Popen", side_effect=AssertionError), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = toolchainctl.main(argv)
                self.assertEqual(before, {p: p.read_bytes() for p in root.iterdir()})
                self.assertNotIn("NEVER_ECHO", out.getvalue() + err.getvalue())
                return code, out.getvalue()
            code, shown = invoke()
            self.assertEqual(code, 0)
            self.assertIn("ssh-relay", shown)
            self.assertNotIn("agent-safe", shown)
            self.assertEqual((code, shown), invoke())
            for invalid in ('{"schema":1,"credentials":{"x":"NEVER_ECHO"}}',
                            '{"schema":1,"managed_files":{}}', '{"schema":1,"managed_tools":{}}',
                            '{"schema":1,"managed_path_entries":{}}', '{"schema":true}',
                            '{"schema":1,"tools":["NEVER_ECHO"]}', '{"schema":1,"schema":1}',
                            '{"schema":1,"tools":[],"tools":["ssh_relay"]}', '[]', '{}', 'x' * 65537):
                plan.write_text(invalid, encoding="utf-8")
                self.assertEqual(invoke()[0], 2)
