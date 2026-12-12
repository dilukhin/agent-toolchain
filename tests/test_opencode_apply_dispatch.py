"""Real npm fixture through toolchainctl apply's managed and core dispatch."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import opencode_legacy
import setup_core
import setup_runtime
import toolchainctl
from setup_lib import STATE_MISSING
import test_opencode_npm_reinstall as fixture


class ApplyDispatchNpmE2E(unittest.TestCase):
    def setUp(self) -> None:
        # Reuse only the disposable HOME, tarballs and loopback registry, not its tests.
        fixture.NpmFreshE2E.setUp(self)

    def run_dispatch(self, steps) -> list[str]:
        # Both publishers would normally target this exact command directory.
        self.env["AGENT_TOOLCHAIN_BIN_DIR"] = str(self.bin)
        config_dir = self.home / ".config" / "opencode"
        plugin = config_dir / "node_modules" / "@opencode" / "plugin" / "package.json"
        plugin.parent.mkdir(parents=True)
        plugin.write_text(json.dumps({"name": "@opencode/plugin", "version": fixture.VERSION}))
        reports = []
        # Both CLI and match-opencode metadata come from the disposable registry.
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(toolchainctl, "resolve_tool_sources", side_effect=lambda specs, **kw: ({"proxy-tools": specs["proxy-tools"]}, {})), \
             patch.object(toolchainctl, "reconcile_public_bin_path", return_value=False), \
             patch.object(toolchainctl, "reconcile_tool_specs", wraps=toolchainctl.reconcile_tool_specs) as managed_tools, \
             patch.object(toolchainctl, "reconcile_pinned_tool_skills", return_value=False), \
             patch.object(setup_core, "reconcile_repo", return_value=(False, STATE_MISSING)), \
             patch.object(setup_core, "reconcile_agent_safe_repo", return_value=(False, STATE_MISSING)), \
             patch.object(setup_runtime._legacy, "report_common_tool_inventory",
                          setup_runtime._legacy.report_common_tool_inventory), \
             patch.object(setup_runtime._legacy, "_resolve_npm_target",
                          setup_runtime._legacy._resolve_npm_target), \
             patch.object(setup_runtime, "report_common_tool_inventory"), \
             patch.object(toolchainctl, "_reconcile_routerai_model_labels", return_value=0), \
             patch.object(toolchainctl, "_managed_phase", wraps=toolchainctl._managed_phase) as managed, \
             patch.object(toolchainctl.setup_core, "main", wraps=setup_core.main) as core:
            for action, available, expected in steps:
                self.optional_available = available
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    rc = toolchainctl.main([action, "--skip-dependency-install"])
                reports.append(output.getvalue())
                self.assertEqual(rc, expected, reports[-1])
                self.assertFalse(self.log.exists(), "npm postinstall/--version must not run")
                if not available:
                    self.assertFalse(self.command.exists(), reports[-1])
        self.assertEqual((managed.call_count, managed_tools.call_count, core.call_count), (len(steps),) * 3)
        return reports

    def test_invalid_config_blocks_install_even_with_available_cli(self) -> None:
        config = self.home / ".config" / "opencode" / "opencode.jsonc"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(b"{")
        report, = self.run_dispatch([("apply", True, 2)])
        self.assertRegex(report, r"modified/conflict\s+OpenCode config")
        self.assertRegex(report, r"skipped\s+OpenCode plugin")
        self.assertFalse(self.command.exists(), report)
        self.assertFalse((config.parent / "agents").exists())
        self.assertEqual(config.read_bytes(), b"{")

    def test_apply_runs_managed_and_core_with_guarded_npm_bin(self) -> None:
        report, = self.run_dispatch([("apply", True, 0)])
        self.assertIn("configured", report)
        self.assertIn("OpenCode CLI", report)
        self.assertTrue(self.command.exists(), report)
        package = (self.prefix / "node_modules/@opencode/cli" if os.name == "nt" else
                   self.prefix / "lib/node_modules/@opencode/cli")
        vendor = package / "bin/opencode.exe"
        self.assertEqual(json.loads((package / "package.json").read_text())["version"], fixture.VERSION)
        self.assertNotEqual(vendor.read_bytes(), fixture.PLACEHOLDER)
        self.assertNotEqual(opencode_legacy.guarded_backend(vendor), vendor)
        self.assertFalse(self.log.exists(), "npm postinstall/--version must not run")
        if os.name != "nt":
            self.assertTrue(self.command.is_symlink())
            self.assertEqual(self.command.resolve(), vendor.resolve())

    def test_off_path_full_apply_recovers_then_check_and_apply_agree(self):
        self.env["PATH"] = os.pathsep.join(self.env["PATH"].split(os.pathsep)[1:])
        failed, recovered, checked, repeated = self.run_dispatch([
            ("apply", False, 2), ("apply", True, 0), ("check", True, 0), ("apply", True, 0),
        ])
        self.assertIn("optionalDependency", failed)
        self.assertRegex(recovered, r"configured\s+OpenCode CLI")
        for report in (checked, repeated):
            self.assertRegex(report, r"up-to-date\s+OpenCode CLI")
            self.assertRegex(report, r"up-to-date\s+защита opencode")
            self.assertRegex(report, r"info\s+OpenCode PATH")


if __name__ == "__main__":
    unittest.main()
