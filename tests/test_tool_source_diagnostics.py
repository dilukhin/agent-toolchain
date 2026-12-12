"""Branch lookup failures must not be reported as a successful local check."""
from contextlib import redirect_stdout
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import setup_runtime
import setup_tools
import toolchainctl


class ToolSourceDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / "state"
        self.calls = []
        self.failure = subprocess.TimeoutExpired(["git", "private-url"], 15)

    def remote(self, cmd, **kwargs):
        self.calls.append(cmd[3])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(cmd[1:3], ["ls-remote", "--refs"])
        if cmd[3].endswith("/ssh_relay.git") and self.failure:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        return subprocess.CompletedProcess(cmd, 0, ("a" * 40 + "\t" + cmd[4] + "\n").encode())

    def phase(self, command):
        out = io.StringIO()
        with patch.object(sys, "argv", ["toolchainctl.py", command]), \
                patch.object(setup_runtime, "_TLDR_RESULTS", {}), \
                patch.object(setup_runtime, "_TLDR_REGISTERED", True), \
                patch.object(setup_tools.shutil, "which", return_value="git"), \
                patch.object(setup_tools.subprocess, "run", side_effect=self.remote), \
                patch.object(toolchainctl, "prepare_state", return_value=(self.data, None, None)), \
                patch.object(toolchainctl, "reconcile_public_bin_path", return_value=False) as path, \
                patch.object(toolchainctl, "reconcile_tool_specs", return_value=False) as tools, \
                patch.object(toolchainctl, "reconcile_pinned_tool_skills", return_value=False) as skills, \
                patch.object(toolchainctl.setup_core, "main", return_value=0) as core, \
                patch.object(toolchainctl, "_reconcile_routerai_model_labels", return_value=0), \
                redirect_stdout(out):
            rc = toolchainctl.main([command])
            setup_runtime._emit_tldr()
        self.assertEqual(list(self.root.iterdir()), [])
        return rc, out.getvalue(), path, tools, skills, core

    def test_timeout_keeps_independent_checks_and_recovery(self):
        rc, output, path, tools, skills, core = self.phase("check")
        self.assertEqual(rc, 2)
        self.assertRegex(output, r"failed\s+Источник ssh_relay")
        self.assertNotIn("modified/conflict", output)
        self.assertNotIn("private-url", output)
        self.assertNotIn("ls-remote", output)
        summary = output.split("Итог:")[-1]
        for message in ("проверка неполная", "ssh_relay", "main", "15 с", "GitHub", "toolchainctl check"):
            self.assertIn(message, summary)
        self.assertNotIn("…", summary)
        self.assertNotIn("--force", output)
        path.assert_called_once()
        core.assert_called_once()
        self.assertTrue(tools.call_args.kwargs["check"])
        self.assertTrue(skills.call_args.kwargs["check"])
        resolved = tools.call_args.args[0]
        self.assertEqual(set(resolved), {"agent-safe", "proxy-tools", "tunnelctl"})
        self.assertIs(resolved, skills.call_args.args[1])
        self.assertEqual(resolved["tunnelctl"].ref, "a" * 40)
        self.assertEqual(len(set(self.calls)), 3)
        self.assertEqual(len(self.calls), 3)
        self.failure = None
        rc, output, _, tools, skills, _ = self.phase("check")
        self.assertEqual(rc, 0)
        self.assertNotIn("Тайм-аут", output)
        self.assertEqual(tools.call_args.args[0]["ssh_relay"].ref, "a" * 40)
        self.assertIs(tools.call_args.args[0], skills.call_args.args[1])

    def test_apply_stops_before_managed_changes(self):
        rc, output, *actions = self.phase("apply")
        self.assertEqual(rc, 2)
        self.assertIn("остановлена", output)
        self.assertIn("toolchainctl apply", output)
        for action in actions:
            action.assert_not_called()

    def test_unavailable_git_does_not_expose_command_or_stderr(self):
        for error in (OSError("private"), subprocess.CompletedProcess([], 128, b"", b"private")):
            self.failure = error
            rc, output, *_ = self.phase("check")
            self.assertEqual(rc, 2)
            self.assertIn("failed", output)
            self.assertNotIn("private", output)
            self.assertNotIn("Тайм-аут", output)

    def test_ambiguous_missing_or_invalid_ref_remains_conflict(self):
        for raw in (b"", b"private refs/heads/main", b"x\ny", b"private refs/heads/other", b"\xff"):
            self.failure = subprocess.CompletedProcess([], 0, raw)
            rc, output, *actions = self.phase("apply")
            self.assertEqual(rc, 2)
            self.assertIn("modified/conflict", output)
            self.assertNotIn("private", output)
            self.assertNotIn("Тайм-аут", output)
            for action in actions:
                action.assert_not_called()
