"""Regression tests for the inherited OpenCode command and empty npm slot."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import setup_inventory
import setup_managed_tools as managed
from setup_lib import Reporter, STATE_CONFLICT
from setup_tools import ToolSpec


class PublicSlotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.public = self.root / "npm-bin" / ("opencode.cmd" if os.name == "nt" else "opencode")
        self.public.parent.mkdir()
        self.release = self.root / "release"
        self.release.mkdir()
        self.spec = ToolSpec(
            name="proxy-tools", source="builtin", runtime="python-builtin",
            update_policy="bundled-with-setup", entrypoints=("opencode",),
            health_contract=(), platforms=(managed.platform_name(),), module="proxy_tools",
        )
        self.manifest = {}
        self.patches = [
            patch.object(managed, "_release_dir", return_value=self.release),
            patch.object(managed, "_owned_release", return_value=True),
            patch.object(managed, "_public_entrypoint", return_value=self.public),
            patch.object(managed, "_manifest_record", side_effect=lambda *args: {
                "entrypoints": {"opencode": {"public_path": str(self.public), "target": str(self.release / "opencode.py")}},
            }),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_guarded_first_does_not_run_generic_resolution_with_npm_first(self):
        old = self.root / "old" / ("opencode.exe" if os.name == "nt" else "opencode")
        old.parent.mkdir()
        old.write_text("guarded previous entrypoint")
        old.chmod(0o755)
        # npm appears first in PATH, but its global prefix is not the public slot.
        npm = self.public.parent / "npm"
        npm.write_text("npm")
        npm.chmod(0o755)
        def which(command):
            return str(npm if command == "npm" else old) if command in {"npm", "opencode"} else None
        report = Reporter()
        with patch.dict(os.environ, {"PATH": os.pathsep.join((str(self.public.parent), str(old.parent)))}), \
             patch.object(managed.shutil, "which", side_effect=which), \
             patch.object(setup_inventory, "raw_opencode_target", return_value=(old.resolve(), [str(old.resolve())])), \
             patch("opencode_legacy.reconcile_installation", return_value=False), \
             patch.object(managed, "run", return_value=subprocess.CompletedProcess([], 0, str(self.root / "other"), "")), \
             patch.object(managed, "_report_resolution", side_effect=AssertionError("generic resolution must not run")):
            managed.reconcile_builtin_tool(self.spec, report, check=False, manifest=self.manifest)
        self.assertFalse(report.has_conflict, report.results)
        self.assertTrue(os.path.lexists(self.public))
        self.assertTrue(any(row.component == "защита opencode" for row in report.results))

    def test_uncertain_npm_prefix_preserves_empty_public_slot(self):
        failures = {
            "timeout": subprocess.TimeoutExpired(["npm", "prefix", "-g"], 15),
            "nonzero": subprocess.CompletedProcess([], 7, "", "prefix unavailable"),
            "empty": subprocess.CompletedProcess([], 0, " \n", ""),
            "relative": subprocess.CompletedProcess([], 0, "relative/path\n", ""),
            "multiline": subprocess.CompletedProcess([], 0, "/one\n/two\n", ""),
        }
        for (name, result) in failures.items():
            for check in (False, True):
                with self.subTest(name=name, check=check):
                    report, manifest = Reporter(), {}
                    def npm_run(*args, **kwargs):
                        if isinstance(result, Exception):
                            raise result
                        return result
                    with patch.object(managed.shutil, "which", side_effect=lambda command: "/usr/bin/npm" if command == "npm" else None), \
                         patch.object(setup_inventory, "raw_opencode_target", side_effect=setup_inventory.OpenCodeNotInstalled("not installed")), \
                         patch.object(managed, "run", side_effect=npm_run), \
                         patch.object(managed, "_reconcile_entrypoint", side_effect=AssertionError("must not publish")):
                        managed.reconcile_builtin_tool(self.spec, report, check=check, manifest=manifest)
                    self.assertFalse(os.path.lexists(self.public))
                    conflicts = [row for row in report.results if row.state == STATE_CONFLICT]
                    self.assertEqual(len(conflicts), 1, report.results)
                    self.assertIn("npm global prefix", conflicts[0].detail)
                    if not check:
                        self.assertNotIn("opencode", manifest["managed_tools"]["proxy-tools"]["entrypoints"])


if __name__ == "__main__":
    unittest.main()
