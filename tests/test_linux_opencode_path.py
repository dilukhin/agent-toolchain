from __future__ import annotations

import os
import subprocess
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import setup_managed_tools  # noqa: E402
import setup_path  # noqa: E402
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
        self.public = mock.patch.object(setup_path, "public_bin_dir", return_value=self.bin)
        self.public.start()
        self.addCleanup(self.public.stop)

    def test_repairs_bash_path_once_and_new_shell_resolves_managed_command(self) -> None:
        self.assertTrue(setup_path.promote_linux_bash_opencode_path(self.native))
        repaired = self.bashrc.read_bytes()
        self.assertFalse(setup_path.promote_linux_bash_opencode_path(self.native))
        self.assertEqual(self.bashrc.read_bytes(), repaired)
        command = subprocess.run(
            ["/bin/bash", "--noprofile", "-ic", "command -v opencode"],
            env=os.environ.copy(), capture_output=True, text=True, check=True,
        )
        self.assertEqual(command.stdout.strip(), str(self.bin / "opencode"))
        self.assertEqual(os.environ["PATH"].split(":")[0], str(self.native.parent))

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
        with mock.patch("setup_inventory.raw_opencode_target", return_value=(self.native, [str(self.native)])), \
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

    def test_refuses_unfamiliar_bashrc_and_preserves_it(self) -> None:
        for content in ("export PATH=/other:$PATH\n", "# agent-toolchain:opencode-path:v1\n"):
            with self.subTest(content=content):
                self.bashrc.write_text(content)
                with self.assertRaises(setup_path.PathOwnershipError):
                    setup_path.promote_linux_bash_opencode_path(self.native)
                self.assertEqual(self.bashrc.read_text(), content)

    def test_refuses_symlink_and_other_shell(self) -> None:
        original = self.bashrc.read_bytes()
        self.bashrc.unlink()
        target = self.home / "other-file"
        target.write_bytes(original)
        self.bashrc.symlink_to(target)
        with self.assertRaises(setup_path.PathOwnershipError):
            setup_path.promote_linux_bash_opencode_path(self.native)
        self.assertEqual(target.read_bytes(), original)
        with mock.patch.dict(os.environ, {"SHELL": "/bin/zsh"}):
            with self.assertRaises(setup_path.PathOwnershipError):
                setup_path.promote_linux_bash_opencode_path(self.native)

    def test_refuses_group_writable_startup_file(self) -> None:
        before = self.bashrc.read_bytes()
        self.bashrc.chmod(0o664)
        with self.assertRaises(setup_path.PathOwnershipError):
            setup_path.promote_linux_bash_opencode_path(self.native)
        self.assertEqual(self.bashrc.read_bytes(), before)

    def test_refuses_unknown_shadow(self) -> None:
        before = self.bashrc.read_bytes()
        with self.assertRaises(setup_path.PathOwnershipError):
            setup_path.promote_linux_bash_opencode_path(self.home / "other/opencode")
        self.assertEqual(self.bashrc.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
