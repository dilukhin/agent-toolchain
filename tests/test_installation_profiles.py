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


class InstallationPreflight(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / "state"
        self.legacy = self.root / "legacy"
        stack.enter_context(mock.patch.dict(os.environ, {
            "AGENT_TOOLCHAIN_STATE_DIR": str(self.state),
            "OPENCODE_SETUP_STATE_DIR": str(self.legacy),
            "AGENT_TOOLCHAIN_REFRESH_MODELS": "1",
        }))
        self.paths = {key: self.root / key for key in ("config", "skills", "credential", "stash", "projects")}
        stack.enter_context(mock.patch.object(toolchainctl, "_default_paths", return_value=self.paths))
        stack.enter_context(mock.patch("subprocess.Popen", side_effect=AssertionError))
        self.install = stack.enter_context(mock.patch.object(toolchainctl, "_install_needed_prerequisites",
                                                             return_value=0))
        self.resolve = stack.enter_context(mock.patch.object(toolchainctl, "resolve_tool_sources",
                                                             side_effect=AssertionError))
        self.refresh = stack.enter_context(mock.patch.object(toolchainctl.setup_model_catalog, "refresh_models"))
        self.log = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.log))
        stack.enter_context(contextlib.redirect_stderr(self.log))

    def snapshot(self):
        return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
                for p in self.root.rglob("*")}

    def test_unknown_or_malformed_state_stops_before_install(self):
        for state in (self.legacy, self.state):
            state.mkdir()
            (state / "unknown").write_text("keep")
            for raw in (None, "{}", '{"schema":true,"managed_files":{}}',
                        '{"schema":2.0,"managed_files":{},"credentials":{},'
                        '"managed_tools":{},"managed_path_entries":{}}'):
                with self.subTest(state=state, raw=raw):
                    if raw is not None:
                        (state / "manifest.json").write_text(raw)
                    before = self.snapshot()
                    self.assertEqual(toolchainctl.main(["apply", "--install-needed"]), 2)
                    self.install.assert_not_called()
                    self.assertEqual(self.snapshot(), before)

    def test_linked_manifest_cannot_supply_ownership(self):
        self.state.mkdir()
        target = self.root / "foreign"
        target.write_text('{"schema":1,"managed_files":{}}')
        try:
            (self.state / "manifest.json").symlink_to(target)
        except OSError:
            self.skipTest("symlinks unavailable")
        before = self.snapshot()
        self.assertEqual(toolchainctl.main(["apply", "--install-needed"]), 2)
        self.install.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_broken_registry_or_models_block_legacy_import(self):
        self.legacy.mkdir()
        (self.legacy / "manifest.json").write_text('{"schema":1,"managed_files":{}}')
        before = self.snapshot()
        for field in ("tools", "dependencies", "manifest_schema", "tool_spec_schema", "source", "markdown_models"):
            with self.subTest(field=field):
                config = profiles.load_config()
                if field == "markdown_models":
                    config["config_defaults"][field] = {}
                elif field == "source":
                    config["managed_environment"]["tools"]["tunnelctl"]["source"] = []
                else:
                    config["managed_environment"][field] = True if "schema" in field else []
                with mock.patch.object(profiles, "load_config", return_value=config):
                    for command in (["check"], ["apply"], ["apply", "--install-needed"]):
                        self.assertEqual(toolchainctl.main(command), 2)
                self.install.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_failed_install_keeps_legacy_and_success_rechecks_before_import(self):
        self.legacy.mkdir()
        (self.legacy / "manifest.json").write_text('{"schema":1,"managed_files":{}}')
        before = self.snapshot()
        self.install.return_value = 2
        self.assertEqual(toolchainctl.main(["apply", "--install-needed"]), 2)
        self.install.assert_called_once()
        self.assertEqual(self.snapshot(), before)

        def concurrent_change():
            self.assertFalse(self.state.exists())
            self.state.mkdir()
            (self.state / "unknown").write_bytes(b"keep")
            return 0

        self.install.side_effect = concurrent_change
        self.assertEqual(toolchainctl.main(["apply", "--install-needed"]), 2)
        self.assertEqual((self.state / "unknown").read_bytes(), b"keep")
        self.assertFalse((self.state / "manifest.json").exists())
        self.resolve.assert_not_called()

    def test_one_config_per_run_without_legacy_helpers(self):
        config = profiles.load_config()
        config["managed_environment"]["dependencies"] = {}
        # A partial registry may contain a standalone tool without legacy checkouts.
        tools = config["managed_environment"]["tools"]
        config["managed_environment"]["tools"] = {"tunnelctl": tools["tunnelctl"]}
        config["config_defaults"]["model"] = "example/from-plan"
        config["config_defaults"]["markdown_models"]["code-reviewer"] = "example/from-plan"
        self.resolve.side_effect = lambda specs, **kw: (specs, {})
        core = toolchainctl.setup_core
        read = Path.read_text

        def read_once(path, *args, **kwargs):
            if path.name == "config_data.json":
                raise AssertionError("configuration reopened after loading the plan")
            return read(path, *args, **kwargs)

        with mock.patch.object(profiles, "load_config", return_value=config) as load, \
                mock.patch.object(Path, "read_text", read_once), \
                mock.patch.object(toolchainctl, "reconcile_public_bin_path", return_value=False), \
                mock.patch.object(toolchainctl, "reconcile_tool_specs", return_value=False) as deploy, \
                mock.patch.object(toolchainctl, "reconcile_pinned_tool_skills", return_value=False) as skills, \
                mock.patch.object(core, "reconcile_npm"), \
                mock.patch.object(core, "reconcile_repo", side_effect=AssertionError), \
                mock.patch.object(core, "reconcile_agent_safe_repo", side_effect=AssertionError):
            for i, action in enumerate(("check", "apply", "check", "apply", "check"), 1):
                before = self.snapshot()
                rc = toolchainctl.main([action])
                self.assertEqual(rc, 0, self.log.getvalue())
                self.assertEqual(load.call_count, i)
                self.assertEqual(self.resolve.call_count, i)
                self.assertEqual(list(deploy.call_args.args[0]), ["tunnelctl"])
                self.assertIs(deploy.call_args.args[0], skills.call_args.args[1])
                if i != 2:
                    self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.paths["projects"].exists())
        actual = json.loads((self.paths["config"] / "opencode.jsonc").read_bytes())
        self.assertEqual(actual["model"], "example/from-plan")
        self.assertIn(b"example/from-plan", (self.paths["config"] / "agents/code-reviewer.md").read_bytes())
        self.assertEqual(self.refresh.call_args.args[0]["default"], "example/from-plan")
