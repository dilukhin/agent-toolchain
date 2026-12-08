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

    def test_apply_runs_managed_and_core_with_guarded_npm_bin(self) -> None:
        # Both publishers would normally target this exact command directory.
        self.env["AGENT_TOOLCHAIN_BIN_DIR"] = str(self.bin)
        config_dir = self.home / ".config" / "opencode"
        plugin = config_dir / "node_modules" / "@opencode" / "plugin" / "package.json"
        plugin.parent.mkdir(parents=True)
        plugin.write_text(json.dumps({"name": "@opencode/plugin", "version": fixture.VERSION}))
        original_target = setup_runtime._resolve_npm_target

        def local_plugin_target(npm: str, package: str, configured: object) -> str | None:
            if package == "@opencode/plugin":
                return fixture.VERSION
            return original_target(npm, package, configured)

        output = io.StringIO()
        # Only unrelated network/install/registry-label work is stubbed: the CLI
        # registry lookup, real npm install/rebuild and core reconcile_npm stay live.
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(toolchainctl, "resolve_tool_specs", side_effect=lambda specs: ({"proxy-tools": specs["proxy-tools"]}, None)), \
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
             patch.object(setup_runtime, "_resolve_npm_target", side_effect=local_plugin_target), \
             patch.object(toolchainctl, "_reconcile_routerai_model_labels", return_value=0), \
             patch.object(toolchainctl, "_managed_phase", wraps=toolchainctl._managed_phase) as managed, \
             patch.object(toolchainctl.setup_core, "main", wraps=setup_core.main) as core, \
             redirect_stdout(output), redirect_stderr(output):
            rc = toolchainctl.main(["apply", "--skip-dependency-install"])

        self.assertEqual(rc, 0, output.getvalue())
        managed.assert_called_once()
        managed_tools.assert_called_once()
        core.assert_called_once()
        self.assertIn("configured", output.getvalue())
        self.assertIn("OpenCode CLI", output.getvalue())
        self.assertTrue(self.command.exists(), output.getvalue())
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


if __name__ == "__main__":
    unittest.main()
