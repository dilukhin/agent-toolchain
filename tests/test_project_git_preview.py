"""Проверки прогноза Git во временных каталогах без подключения к сети."""
from contextlib import nullcontext, redirect_stdout
import http.client
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import setup_project_git as preview
import bootstrap_core as bootstrap


def rows(tool="allow", shell="allow"):
    return {name: {"git_status": tool, "shell": shell} for name in preview.COMMANDS}


class PreviewTests(unittest.TestCase):
    def test_decisions(self):
        for first, last, expected in ((rows(), rows(), "allow"), (rows("ask"), rows(), "ask"),
                                      (rows(), rows(shell="ask"), "ask"), (rows("deny"), rows(), "deny"),
                                      (rows("ask"), rows(shell="deny"), "deny")):
            for trusted in (True, False):
                report = preview.forecast(False, trusted, first, last)
                self.assertFalse(report["tool_enabled"])
                self.assertIsNone(report["ui_prompts"])
                for mode in preview.COMMANDS:
                    case = report["cases"][mode]
                    self.assertEqual(case["permissions"], expected)
                    self.assertEqual(case["with_current_trust"], expected if trusted else "unavailable")
        with self.assertRaises(ValueError):
            preview.forecast(False, True, rows(), rows("other"))

    def test_no_execution_or_approval(self):
        actions = []
        pending = []

        def api(path, body=None, method=None):
            if path == "/api/session":
                return {"data": {"id": "ses_test"}}
            if method == "DELETE":
                actions.append("deleted")
            elif path.endswith("/reply"):
                self.assertEqual(body, {"decision": "reject"})
                pending.clear()
            elif body is None:
                return {"data": pending}
            else:
                self.assertTrue(path.endswith("/permission"))
                self.assertEqual(body["save"], [])
                actions.append((body["action"], body["resources"][0]))
                pending.append(dict(body, id="per_test", effect="ask"))
                return {"data": pending[0]}

        with patch.object(preview, "layers", return_value="fixed"):
            self.assertEqual(preview.permissions(api, Path.cwd())[0], rows("ask", "ask"))
        self.assertEqual(actions, [("git_status", "short"), ("shell", "git status --short"),
                                   ("git_status", "branch"), ("shell", "git status --short --branch"), "deleted"])

    def test_changed_during_probe(self):
        root = Path.cwd()
        initial = ("core", "id", False, {"binding": "active"})
        with patch.object(preview, "conditions", side_effect=[initial, (*initial[:3], None)]), \
                patch.object(preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})), \
                patch.object(preview, "guarded_opencode_target", return_value=(None, [sys.executable])), \
                patch.object(preview.subprocess, "run") as run, \
                patch.object(preview, "server", return_value=nullcontext(None)), \
                patch.object(preview, "permissions", return_value=(rows(), "stamp")):
            run.return_value.stdout = "2.4.6"
            with self.assertRaises(ValueError):
                preview.inspect(root)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], [sys.executable, "--version"])

    def test_installed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = Path(tmp).resolve() / "core"
            root = core.parent / "project"
            root.mkdir()
            with patch.object(bootstrap, "REQUIRED_FILES", ("project_git_status.py",)), \
                    patch.object(bootstrap, "REQUIRED_TREES", ("templates/git-status-v2",)):
                source = preview.CORE
                bootstrap._copy_payload(source, core, bootstrap.source_fingerprint(source))
                with patch.object(preview, "CORE", core):
                    preview.installed(root)
                    with self.assertRaises(ValueError):
                        preview.installed(core.parent)
                    for name in preview.PINS:
                        target = core / name
                        original = target.read_bytes()
                        target.write_bytes(original + b" ")
                        with self.assertRaises(ValueError):
                            preview.installed(root)
                        target.write_bytes(original)

    def test_project_interpreter_refused_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            local = root / "node.exe"
            local.touch()
            external = str(Path(sys.executable).resolve())
            preview.command_paths(root, [external, external])
            for command in ([str(local), external], [external, str(local)], ["node", external], []):
                with patch.object(preview, "conditions"), patch.object(
                        preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})), \
                        patch.object(preview, "guarded_opencode_target", return_value=(None, command)), \
                        patch.object(preview.subprocess, "run") as run:
                    with self.assertRaises(ValueError):
                        preview.inspect(root)
                    run.assert_not_called()

    def test_report_does_not_expose_details(self):
        for error in (ValueError("private"), http.client.IncompleteRead(b"private", 12),
                      http.client.BadStatusLine("private")):
            output = io.StringIO()
            with patch.object(preview, "inspect", side_effect=error), redirect_stdout(output):
                self.assertEqual(preview.run_preview(Path.cwd(), True), 2)
            self.assertEqual(json.loads(output.getvalue()),
                             {"schema": 1, "mode": "git-preview", "error": "unverified"})


if __name__ == "__main__":
    unittest.main()
