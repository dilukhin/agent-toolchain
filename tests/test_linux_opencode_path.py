from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import setup_managed_tools  # noqa: E402
from setup_lib import Reporter, STATE_CONFIGURED, STATE_CONFLICT  # noqa: E402


@unittest.skipUnless(os.name == "posix", "Bash PATH repair is Linux-only")
class LinuxOpenCodePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.bin = self.home / ".local/bin"
        self.native = self.home / ".opencode/bin/opencode"
        self.bin.mkdir(parents=True)
        self.native.parent.mkdir(parents=True)
        self.native.write_text("#!/bin/sh\nexit 0\n")
        self.native.chmod(0o755)
        (self.bin / "opencode").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "opencode").chmod(0o755)
        self.bashrc = self.home / ".bashrc"
        self.bashrc.write_text(
            f"export PATH={self.native.parent}:$PATH\n"
            'case ":$PATH:" in\n  *":$HOME/.local/bin:"*) ;;\n'
            '  *) export PATH="$HOME/.local/bin:$PATH" ;;\nesac\n'
        )
        self.bashrc.chmod(0o644)
        self.env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "SHELL": "/bin/bash",
             "PATH": f"{self.native.parent}:{self.bin}:/usr/bin:/bin"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_check_does_not_change_bashrc(self) -> None:
        before = self.bashrc.read_bytes()
        with mock.patch("setup_inventory.raw_opencode_target", return_value=(self.native, [str(self.native)])), \
                mock.patch.object(setup_managed_tools, "_public_entrypoint",
                                  return_value=self.bin / "opencode"):
            reporter = Reporter()
            setup_managed_tools._check_opencode_guard(
                mock.Mock(), self.bin / "opencode", reporter, True, {},
            )
        self.assertEqual(self.bashrc.read_bytes(), before)
        self.assertEqual(reporter.results[-1].state, STATE_CONFLICT)

    def test_apply_protects_native_path_without_changing_inherited_shell(self) -> None:
        shutil.copy2("/bin/true", self.native)  # inert native fixture, never launched during apply
        before = self.bashrc.read_bytes()
        import opencode_legacy as legacy
        sha = legacy._digest(self.native)
        refused = Reporter()
        with mock.patch("setup_inventory.raw_opencode_target", return_value=(self.native, [str(self.native)])):
            setup_managed_tools._check_opencode_guard(mock.Mock(), self.bin / "opencode", refused, False, {})
        self.assertTrue(refused.has_conflict)
        self.assertIn(sha, refused.results[-1].detail)
        self.assertEqual(legacy._digest(self.native), sha)
        with mock.patch("setup_inventory.raw_opencode_target", return_value=(self.native, [str(self.native)])), \
                mock.patch.dict(legacy._NATIVE_RELEASES, {sha: "2.4.2"}), \
                mock.patch.object(setup_managed_tools, "_public_entrypoint",
                                  return_value=self.bin / "opencode"):
            reporter = Reporter()
            setup_managed_tools._check_opencode_guard(
                mock.Mock(), self.bin / "opencode", reporter, False, {},
            )
        self.assertTrue(any(r.state == STATE_CONFIGURED for r in reporter.results))
        self.assertFalse(reporter.has_conflict, reporter.results)
        self.assertEqual(self.bashrc.read_bytes(), before)
        self.assertIn(str(self.native), reporter.results[-1].detail)
        self.assertEqual(os.environ["PATH"].split(":")[0], str(self.native.parent))

if __name__ == "__main__":
    unittest.main()
