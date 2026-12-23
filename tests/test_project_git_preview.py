"""Проверки прогноза Git во временных каталогах без подключения к сети."""
from contextlib import contextmanager, nullcontext, redirect_stdout
import http.client
import io
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import setup_project_git as preview
import bootstrap_core as bootstrap


def controls(shell="allow"):
    return {mode: {"shell": shell} for mode in preview.COMMANDS}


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
            (child / ".git/objects").mkdir(parents=True)
            (child / ".git/refs").mkdir()
            (child / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")
            provider.return_value.lookup.side_effect = lambda identity: (
                {"scopes": ["git_read"]} if identity["requested_root"] == str(parent) else None)
            state = preview.revision_conditions(parent, "repo")
            self.assertFalse(state["trusted"])
            self.assertEqual(provider.return_value.lookup.call_args.args[0], state["child"])
            (parent / ".git").touch()
            with self.assertRaises(ValueError):
                preview.revision_conditions(parent, "repo")
            (parent / ".git").unlink()
            (child / ".git").rename(child / "original")
            (child / ".git").write_text("gitdir: ../other")
            with self.assertRaises(ValueError):
                preview.revision_conditions(parent, "repo")

    def test_revision_plan_is_conditional_and_rechecks_state(self):
        state = {"trusted": False, "child_profile": True}
        before = {"verify": {"git_revision": "ask", "shell": "allow"},
                  "refs": {"git_revision": "allow", "shell": "deny"}}
        limited = {m: {"git_revision": "ask", "shell": "ask"} for m in before}
        before.update(controls())
        limited.update(controls("ask"))
        with patch.object(preview, "revision_conditions", return_value=state) as observe, \
                patch.object(preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})), \
                patch.object(preview, "revision_launch", return_value=(["fixture"], "same")), \
                patch.object(preview, "probe_version", return_value="2.4.6"), \
                patch.object(preview, "server", return_value=nullcontext(None)), \
                patch.object(preview, "permissions") as decisions:
            args = (Path.cwd(), "repo", "b" * 40)
            decisions.side_effect = [(before, "same"), (limited, "same")]
            data = preview.revision_plan(*args)
            self.assertTrue(data["child_profile_enabled"])
            self.assertFalse(data["parent_profile_enabled"])
            self.assertEqual(data["extra_asks"], ["verify", "refs"])
            self.assertTrue(data["cases"]["refs"]["ask_before_deny"])
            self.assertEqual(data["direct_extra_asks"], ["verify"])
            self.assertFalse(data["save_verified"])
            self.assertTrue(all(x["extra_ask"] for x in data["status_controls"].values()))
            for name in ("sample", "nested", "workspace-trust.json"):
                decisions.side_effect = [(before, "same"), (limited, "same")]
                other = preview.revision_plan(Path.cwd(), name, args[-1])
                self.assertFalse(other["fixture_name_supported"])
                self.assertIsNone(other["direct_extra_asks"])
                self.assertEqual(other["cases"]["verify"]["direct_shell"], "unknown")
                self.assertEqual(other["cases"]["verify"]["original"], before["verify"])
                self.assertEqual(other["cases"]["refs"]["direct_shell"], "deny")
                with self.subTest(repository=name):
                    self.check_revision_names(other, name)
            self.check_revision_names(data, "repo")
            self.assertEqual(data["cases"]["refs"]["permissions"], "deny")
            self.assertEqual(data["cases"]["verify"]["with_current_trust"], "unavailable")
            self.assertNotIn(args[-1], json.dumps(data))
            self.assertIsNone(data["ui_prompts"])
            decisions.side_effect = [(before, "same"), (limited, "changed")]
            with self.assertRaises(ValueError):
                preview.revision_plan(*args)
            decisions.side_effect = [(before, "same"), (limited, "same")]
            observe.side_effect = [state, state, state, {**state, "trusted": True}]
            with self.assertRaises(ValueError):
                preview.revision_plan(*args)

    def check_revision_names(self, report, name):
        output = io.StringIO()
        with patch.object(preview, "revision_plan", return_value=report), redirect_stdout(output):
            self.assertEqual(preview.run_revision_plan(Path.cwd(), name, "b" * 40, False), 0)
        text = output.getvalue()
        self.assertNotIn("Имя вне испытанной схемы", text)
        self.assertIn("Пригодность копии для исполнения не подтверждена", text)
        self.assertEqual("Имя совпадает с repo" in text, name == "repo")
        self.assertEqual("проверено только имя repo" in text, name != "repo")
        self.assertEqual("Имя совпадает с sample" in text, name == "sample")
        self.assertEqual("Совпадает только форма имени" in text, name in ("repo", "nested"))
        self.assertEqual("для такого имени не проверена" in text, name == "workspace-trust.json")
        if name not in ("repo", "sample"):
            self.assertNotIn(name, text)

    def test_revision_matrix_and_text(self):
        for tool, shell, final, first, second, extra in (
            ("allow", "allow", "allow", None, None, False),
            ("allow", "ask", "ask", "shell", None, False),
            ("allow", "deny", "deny", None, None, False),
            ("ask", "allow", "ask", "git_revision", None, True),
            ("ask", "ask", "ask", "git_revision", "shell", True),
            ("ask", "deny", "deny", "git_revision", None, True),
            ("deny", "allow", "deny", None, None, False),
            ("deny", "ask", "deny", None, None, False),
            ("deny", "deny", "deny", None, None, False),
        ):
            with self.subTest(tool=tool, shell=shell):
                pair = {"git_revision": tool, "shell": shell}
                row = preview.revision_case(pair, pair, trusted=True, supported=True)
                self.assertEqual((row["permissions"], row["first_ask"], row["second_ask"],
                                  row["extra_ask"]), (final, first, second, extra))
                self.assertEqual(row["ask_before_deny"], tool == "ask" and shell == "deny")
                self.assertEqual(row["direct_shell"], "deny" if shell == "deny" else "ask")
                self.assertEqual(row["direct_extra_ask"], shell == "allow")
                cases = dict.fromkeys(("refs", "verify"), row)
                report = {"child_profile_enabled": False, "git_read_confirmed": True,
                          "fixture_name_supported": True, "status_controls": preview.status_controls(controls(), controls()),
                          "exact_call": preview.exact_call_forecast("repo", cases, True), "cases": cases,
                          "extra_asks": ["refs", "verify"] if extra else []}
                output = io.StringIO()
                with patch.object(preview, "revision_plan", return_value=report), redirect_stdout(output):
                    self.assertEqual(preview.run_revision_plan(Path.cwd(), "repo", "a"*40, False), 0)
                for phrase, shown in (("Первый запрос", bool(first)), ("второй запрос", bool(second)),
                                      ("запретит операцию", tool == "ask" and shell == "deny"),
                                      ("Прямой вызов добавит", shell == "allow"),
                                      ("Возможен дополнительный", extra)):
                    self.assertEqual(output.getvalue().count(phrase), 2 if shown else 0)
                original = preview.revision_case(pair, dict.fromkeys(pair, "allow"), trusted=True, supported=True)
                self.assertEqual(original["permissions"], final)
                self.assertEqual(original["first_ask"], first)

    def test_exact_call_uses_both_checks_and_never_issues_rights(self):
        for tool in ("allow", "ask", "deny"):
            for shell in ("allow", "ask", "deny"):
                pair = {"git_revision": tool, "shell": shell}
                for trusted in (True, False):
                    row = preview.revision_case(pair, pair, trusted=trusted, supported=False)
                    cases = dict.fromkeys(("refs", "verify"), row)
                    for name in ("sample", "alpha", "repo", "a" * 24):
                        result = preview.exact_call_forecast(name, cases, trusted)
                        self.assertFalse(result["enabled"])
                        self.assertTrue(result["name_shape_matches"])
                        self.assertEqual(result["fixture_name_matches"], name == "sample")
                        for item in result["cases"].values():
                            self.assertEqual(item["rule_result"], row["permissions"])
                            self.assertEqual(item["extra_ask"], tool == "ask")
                            self.assertEqual(item["keeps_original_allow_if_routed"],
                                             (trusted and tool == "allow") if shell == "allow" else None)
                    for name in ("abc", "A_test", "workspace-trust.json", "a" * 25):
                        result = preview.exact_call_forecast(name, cases, trusted)
                        self.assertFalse(result["name_shape_matches"])
                        for item in result["cases"].values():
                            self.assertIsNone(item["extra_ask"])
                            self.assertIsNone(item["keeps_original_allow_if_routed"])
                            self.assertEqual(item["rule_result"], "deny" if "deny" in pair.values() else "unknown")

    def test_revision_changed_component_stops_before_next_server(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "session"
            project.mkdir()
            origin, node, script = [root / name for name in ("shim", "node", "script")]
            for index, file in enumerate((origin, node, script)):
                for when in (0, 1, 2):
                    for path in (origin, node, script):
                        path.write_bytes(b"fixture-a")
                    pair = {"git_revision": "allow", "shell": "allow"}
                    result = (dict.fromkeys(("verify", "refs"), pair), "same")
                    calls = 0

                    def change(*args, **kwargs):
                        nonlocal calls
                        calls += 1
                        if calls == when:
                            file.write_bytes(b"fixture-b")
                        return result

                    def version(*args, **kwargs):
                        if when == 0:
                            file.write_bytes(b"fixture-b")
                        return subprocess.CompletedProcess([], 0, "2.4.6")

                    with self.subTest(component=index, when=when), \
                            patch.object(preview, "revision_conditions", return_value={}), \
                            patch.object(preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})), \
                            patch.object(preview, "guarded_opencode_target", return_value=(origin, [str(node), str(script)])), \
                            patch.object(preview.subprocess, "run", side_effect=version), \
                            patch.object(preview, "server", return_value=nullcontext(None)) as server, \
                            patch.object(preview, "permissions", side_effect=change), redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(preview.run_revision_plan(project, "repo", "b"*40, True), 2)
                        self.assertEqual(server.call_count, when)
                        self.assertEqual(json.loads(out.getvalue()),
                                         {"schema": 1, "mode": "revision-plan", "error": "unverified"})

    def test_revision_revoked_while_finishing(self):
        from setup_manifest import empty_manifest
        from setup_workspace_trust import _change

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            parent = root / "session"
            child = parent / "repo"
            (child / ".git/objects").mkdir(parents=True)
            (child / ".git/refs").mkdir()
            (child / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")
            program = root / "program"
            program.write_bytes(b"fixture")
            pair = {"git_revision": "allow", "shell": "allow"}
            answers = ({**dict.fromkeys(("refs", "verify"), pair), **controls()}, "same")
            args = (parent, "repo", "a" * 40)
            digest = preview.hashlib.file_digest
            env = dict.fromkeys(("LOCALAPPDATA", "XDG_STATE_HOME"), str(root / "state"))
            with patch.dict(os.environ, env), patch.object(preview, "installed", return_value="core"), \
                    patch.object(preview.profile, "active", return_value=False), \
                    patch.object(preview, "guarded_opencode_target", return_value=(program, [str(program)])), \
                    patch.object(preview, "probe_version", return_value="2.4.6"), \
                    patch.object(preview, "server", return_value=nullcontext(None)) as server, \
                    patch.object(preview, "permissions", return_value=answers):
                state = preview.canonical_state_dir()
                self.assertTrue(state.is_relative_to(root))
                state.mkdir(parents=True)
                (state / "manifest.json").write_text(json.dumps(empty_manifest()), encoding="utf-8")

                @contextmanager
                def environment():
                    yield {}
                    if when == "close":
                        self.assertTrue(_change(state, "remove", str(child)))

                def hash_program(stream, algorithm):
                    result = digest(stream, algorithm)
                    if when == "digest" and server.call_count == 2 and Path(stream.name) == program:
                        self.assertTrue(_change(state, "remove", str(child)))
                    return result

                for when in ("digest", "close"):
                    with self.subTest(when=when):
                        self.assertTrue(_change(state, "add", str(child), ["git_read"]))
                        server.reset_mock()
                        with patch.object(preview.proxy_tools, "project_probe_environment", environment), \
                                patch.object(preview.hashlib, "file_digest", side_effect=hash_program), \
                                redirect_stdout(io.StringIO()) as out:
                            code = preview.run_revision_plan(*args, as_json=True)
                        self.assertEqual(server.call_count, 2)
                        self.assertEqual(code, 2)
                        self.assertEqual(json.loads(out.getvalue()),
                                         {"schema": 1, "mode": "revision-plan", "error": "unverified"})
                        with patch.object(preview.proxy_tools, "project_probe_environment", return_value=nullcontext({})):
                            report = preview.revision_plan(*args)
                        self.assertFalse(report["git_read_confirmed"])
                        for row in report["cases"].values():
                            self.assertEqual(row["permissions"], "allow")
                            self.assertEqual(row["with_current_trust"], "unavailable")

    def test_revision_environment_overrides(self):
        for key in ("GIT_DIR", "git_work_tree", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_NAMESPACE"):
            with patch.dict(os.environ, {key: "private"}), patch.object(preview, "server") as launch, \
                    patch.object(preview.proxy_tools, "project_probe_environment") as env:
                with self.assertRaises(ValueError):
                    preview.revision_plan(Path.cwd(), "repo", "b"*40)
                launch.assert_not_called()
                env.assert_not_called()
            with self.assertRaises(ValueError):
                preview.revision_environment({key: "private"})

    def test_revision_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            meta = Path(temp).resolve() / ".git"
            meta.mkdir()
            with self.assertRaises(OSError):
                preview.revision_layout(meta)
            (meta / "objects/info").mkdir(parents=True)
            (meta / "refs").mkdir()
            (meta / "HEAD").touch()
            with self.assertRaises(ValueError):
                preview.revision_layout(meta)
            (meta / "HEAD").write_bytes(b"ref: refs/heads/main\n")
            preview.revision_layout(meta)
            for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates", "config.worktree"):
                (meta / name).touch()
                with self.assertRaises(ValueError):
                    preview.revision_layout(meta)
                (meta / name).unlink()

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

        actions.clear()
        queries = {**preview.revision_commands("sample", "a" * 40), **preview.COMMANDS}
        with patch.object(preview, "layers", return_value="fixed"):
            preview.permissions(api, Path.cwd(), commands=queries, tool="git_revision")
        self.assertEqual(actions, [("git_revision", "verify"), ("shell", queries["verify"]),
                                   ("git_revision", "refs"), ("shell", queries["refs"]),
                                   ("shell", "git status --short"), ("shell", "git status --short --branch"),
                                   "deleted"])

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
