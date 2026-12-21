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
    def test_revision_command_forms_and_bad_arguments(self):
        oid = "a" * 40
        folder = r".\repo" if sys.platform == "win32" else "./repo"
        self.assertEqual(preview.revision_commands("repo", oid), {
            "verify": f"git --no-optional-locks --no-lazy-fetch -C {folder} rev-parse --verify '{oid}^{{commit}}'",
            "refs": f"git --no-optional-locks -C {folder} rev-parse HEAD origin/main"})
        with patch.object(preview, "server") as launch:
            for name in ("", "..", "/repo", "a/b", r"a\b", "a.", "a b", "a&&b", "a:stream",
                         ".git", "a\n", "a*", "a'"):
                with self.assertRaises(ValueError):
                    preview.revision_plan(Path.cwd(), name, oid)
            for value in (oid[:-1], oid + "\n", "HEAD", oid + "^{commit}", oid + " && echo"):
                with self.assertRaises(ValueError):
                    preview.revision_plan(Path.cwd(), "repo", value)
            launch.assert_not_called()

    def test_child_trust_does_not_follow_the_parent(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(preview, "installed", return_value="core"), \
                patch.object(preview.profile, "active", return_value=False), \
                patch.object(preview, "WorkspaceTrustProvider") as provider:
            parent = Path(temp).resolve()
            child = parent / "repo"
            (child / ".git").mkdir(parents=True)
            provider.return_value.lookup.side_effect = lambda identity: (
                {"scopes": ["git_read"]} if identity["requested_root"] == str(parent) else None)
            state = preview.revision_conditions(parent, "repo")
            self.assertFalse(state["trusted"])
            self.assertEqual(provider.return_value.lookup.call_args.args[0], state["child"])
            (parent / ".git").touch()
            with self.assertRaises(ValueError):
                preview.revision_conditions(parent, "repo")
            (parent / ".git").unlink()
            (child / ".git").rmdir()
            (child / ".git").write_text("gitdir: ../other")
            with self.assertRaises(ValueError):
                preview.revision_conditions(parent, "repo")

    def test_revision_plan_is_conditional_and_rechecks_state(self):
        state = {"trusted": False, "child_profile": True}
        before = {"verify": {"git_revision": "ask", "shell": "allow"},
                  "refs": {"git_revision": "allow", "shell": "deny"}}
        limited = {m: {"git_revision": "ask", "shell": "ask"} for m in before}
        with patch.object(preview, "revision_conditions", return_value=state) as observe, \
                patch.object(preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})), \
                patch.object(preview, "probe_command", return_value=(["fixture"], "2.4.6")), \
                patch.object(preview, "server", return_value=nullcontext(None)), \
                patch.object(preview, "permissions") as decisions:
            args = (Path.cwd(), "repo", "b" * 40)
            decisions.side_effect = [(before, "same"), (limited, "same")]
            data = preview.revision_plan(*args)
            self.assertTrue(data["child_profile_enabled"])
            self.assertFalse(data["parent_profile_enabled"])
            self.assertEqual(data["extra_asks"], ["verify"])
            self.assertEqual(data["cases"]["refs"]["permissions"], "deny")
            self.assertEqual(data["cases"]["verify"]["with_current_trust"], "unavailable")
            self.assertNotIn(args[-1], json.dumps(data))
            self.assertIsNone(data["ui_prompts"])
            decisions.side_effect = [(before, "same"), (limited, "changed")]
            with self.assertRaises(ValueError):
                preview.revision_plan(*args)
            decisions.side_effect = [(before, "same"), (limited, "same")]
            observe.side_effect = [state, state, {**state, "trusted": True}]
            with self.assertRaises(ValueError):
                preview.revision_plan(*args)

    def test_revision_error_is_anonymous(self):
        output = io.StringIO()
        with patch.object(preview, "revision_plan", side_effect=ValueError("private")), redirect_stdout(output):
            self.assertEqual(preview.run_revision_plan(Path.cwd(), "repo", "b"*40, True), 2)
        self.assertEqual(json.loads(output.getvalue()),
                         {"schema": 1, "mode": "revision-plan", "error": "unverified"})

    def test_plan_compares_current_profile_with_tool_and_return(self):
        from setup_project_profile import LABELS
        base = dict.fromkeys(LABELS, "allow")
        base.update(search="ask", edit="ask", outside="ask")
        profile = dict(base, search="allow", edit="allow", protected="deny", destructive="deny",
                       branch_status="ask", compound="ask")
        git = preview.forecast(False, False, rows(), rows("ask", "ask"))
        report = preview.transition(git, base, profile, profile)
        self.assertEqual(report["new_allows"], ["search", "edit"])
        self.assertEqual(report["extra_asks"], ["git_status", "compound", "branch_status"])
        self.assertIn("protected", report["restored_allows"])
        self.assertEqual(report["two_checks_ask"], ["short", "branch"])
        self.assertEqual(report["git_checks"]["branch"]["with_current_trust"], "unavailable")
        self.assertFalse(report["tool_enabled"])
        output = io.StringIO()
        with redirect_stdout(output):
            preview.print_plan(report)
        self.assertIn("Прогноз условный", output.getvalue())
        self.assertIn("Обе проверки", output.getvalue())
        git = preview.forecast(True, True, rows(), rows())
        report = preview.transition(git, base, profile, profile)
        self.assertEqual(report["new_allows"], ["branch_status"])
        self.assertEqual(report["extra_asks"], [])
        self.assertEqual(report["direct_shell"], {"short": "ask", "branch": "ask"})
        self.assertEqual(report["restored_allows"], [])

    def test_plan_rejects_mismatch_and_preserves_deny(self):
        from setup_project_profile import LABELS
        base = dict.fromkeys(LABELS, "ask")
        base.update(edit="deny", git_status="deny", branch_status="deny")
        profile = dict(base, protected="deny", destructive="deny")
        git = preview.forecast(True, True, rows(shell="deny"), rows(shell="deny"))
        plan = preview.transition(git, base, profile, dict(profile, search="unknown"))
        self.assertEqual(plan["direct_shell"], {"short": "deny", "branch": "deny"})
        self.assertEqual(plan["unknown_cases"], ["search"])
        for changed in (dict(profile, edit="allow"), dict(profile, protected="ask"),
                        dict(profile, compound="allow"), dict(profile, outside="allow"),
                        dict(profile, read="unexpected"), dict(profile, extra="ask")):
            with self.assertRaises(ValueError):
                preview.transition(git, base, profile, changed)
        with self.assertRaises(ValueError):
            preview.transition(git, dict(base, git_status="ask"), profile, profile)

    def test_plan_refuses_external_link_or_changed_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sample = root / "sample.txt"
            sample.write_bytes(b"fixture")
            initial = preview.sample_file(root, sample.name)
            sample.write_bytes(b"changed content")
            self.assertNotEqual(initial, preview.sample_file(root, sample.name))
            for invalid in ("", "..", str(sample), "../sample.txt", "workspace-trust.json", "x:y"):
                with self.assertRaises(ValueError):
                    preview.sample_file(root, invalid)
            other = root / "other.txt"
            other.hardlink_to(sample)
            with self.assertRaises(ValueError):
                preview.sample_file(root, sample.name)

    def test_plan_failure_is_anonymous(self):
        with patch.object(preview, "inspect", side_effect=ValueError("private")):
            result = io.StringIO()
            with redirect_stdout(result):
                self.assertEqual(preview.run_preview(Path.cwd(), True, "private.txt"), 2)
            self.assertEqual(json.loads(result.getvalue()), {"schema": 1, "mode": "git-plan", "error": "unverified"})

    def test_rule_shape(self):
        default = {"action": "*", "resource": "*", "effect": "ask"}
        pair = rows("ask")
        classify = preview.rule_shape
        self.assertEqual(classify([default], pair, pair), "general_candidate")
        for effect in ("ask", "deny", "allow"):
            direct = dict(default, action="git_status", effect=effect)
            self.assertEqual(classify([default, direct], pair, pair), "tool_rule")
        for bad in (None, [], [None], [dict(default, action="git_*")], [dict(default, resource="short")],
                    [dict(default, effect="invalid")], [default, dict(default, effect="allow")],
                    [default, dict(default, action="git", extra="unknown")]):
            self.assertEqual(classify(bad, pair, pair), "unknown")
        for changed in (rows("deny"), rows("ask", "deny"), rows("ask", "ask"), rows()):
            self.assertEqual(classify([default], pair, changed), "different_decisions")
            self.assertEqual(classify([default], changed, pair), "different_decisions")

    def test_source_bound_to_observed_decisions(self):
        import hashlib
        rules = [{"action": "*", "resource": "*", "effect": "ask"}]
        agents = [{"id": "build", "permissions": rules}]
        saved = []
        stamp = hashlib.sha256(json.dumps([rules, saved], sort_keys=True).encode()).hexdigest()

        def api(path):
            return {"data": {"/api/agent": agents, "/api/permission/saved": saved}[path]}

        self.assertEqual(preview.checked_rules(api, stamp), rules)
        saved.append("private")
        with self.assertRaises(ValueError):
            preview.checked_rules(api, stamp)
        saved.clear()
        agents.append(agents[0])
        with self.assertRaises(ValueError):
            preview.checked_rules(api, stamp)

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
