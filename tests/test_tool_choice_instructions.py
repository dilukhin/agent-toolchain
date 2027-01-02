"""Offline delivery fixture. No application, model, installer or network call."""
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import bootstrap_core
import setup_lib as lib
import toolchainctl as ctl


TITLE = "## Выбор инструмента чтения"
OFF = ("\r\n" + TITLE + "\r\nСтандартная подсказка отключена.\r\n").encode()
PROGRESS = "## Комментарии о ходе работы"


class ToolChoice(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "config" / "AGENTS.md"
        self.dest.parent.mkdir()
        self.manifest = {"managed_files": {}}

    def reconcile(self, check=False):
        report = lib.Reporter()
        lib.reconcile_agents_file(
            destination=self.dest, template_data=b"# fixture\n", source_label="fixture",
            manifest=self.manifest, reporter=report, check=check, force=False,
            state_dir=self.root / "state")
        return {r.component: r for r in report.results}

    def preview(self, state, *, standard=True):
        manifest = copy.deepcopy(self.manifest)
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        result = self.reconcile(check=True)
        self.assertEqual(result["global AGENTS.md"].state, state)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.manifest, manifest)
        if state == lib.STATE_CONFLICT:
            self.assertNotIn("OpenCode tool choice", result)
        else:
            hint = result["OpenCode tool choice"]
            self.assertEqual(hint.state, lib.STATE_INFO)
            self.assertIn("стандартная подсказка" if standard else "раздел владельца", hint.detail)

    def test_scoped_advice_inside_bootstrap_only(self):
        self.preview(lib.STATE_MISSING)
        self.reconcile()
        raw = self.dest.read_text(encoding="utf-8")
        self.assertEqual(raw.count(TITLE), 1)
        block = raw.split(lib._AGENT_TOOLCHAIN_AGENTS_BLOCK_START)[1].split(lib._AGENT_TOOLCHAIN_AGENTS_BLOCK_END)[0]
        self.assertIn(lib._TOOL_CHOICE_V1, block)
        self.assertLessEqual(len(lib._TOOL_CHOICE_V1.encode()), 1800)
        for part in ("основной `build`", "Windows и Linux", "Для дочерних агентов",
                     "текущего поручения и проекта", "не даёт прав", "ASK и DENY",
                     "полный результат", "`read`", "`glob`", "`grep`", "не читай секреты",
                     "проверенный `git_revision`", "доступен в сеансе", "Сверь имя и привязку",
                     "mode=refs", "HEAD и origin/main по порядку", "mode=verify", "`oid`",
                     "40 знаков 0–9, a–f", "без передачи пути", "Не обходи решение"):
            self.assertIn(part, lib._TOOL_CHOICE_V1)
        self.assertEqual(set(self.manifest["managed_files"]), {"global AGENTS.md", "OpenCode managed instructions"})
        self.preview(lib.STATE_OK)

    def test_old_progress_block_without_manifest_and_owner_overrides(self):
        managed = lib._managed_instructions_path(self.dest)
        old = lib._managed_agents_block(managed, tool_choice=False).replace(b"\n", b"\r\n")
        prefix = b"\xef\xbb\xbf# Windows\r\n"
        self.dest.write_bytes(prefix + old)
        self.preview(lib.STATE_OUTDATED)
        self.reconcile()
        installed = self.dest.read_bytes()
        self.assertTrue(installed.startswith(prefix))
        self.assertIn(lib._TOOL_CHOICE_V1.encode().replace(b"\n", b"\r\n"), installed)
        self.dest.write_bytes(installed + OFF)
        self.preview(lib.STATE_OUTDATED, standard=False)
        self.reconcile()
        self.assertEqual(self.dest.read_bytes(), prefix + old + OFF)
        self.preview(lib.STATE_OK, standard=False)
        self.dest.write_bytes(prefix + old)
        self.preview(lib.STATE_OUTDATED)
        self.reconcile()
        self.assertEqual(self.dest.read_bytes(), installed)

    def test_owner_sections_are_independent_before_install(self):
        user = (PROGRESS + "\nМоё правило.\n").encode() + OFF
        self.dest.write_bytes(user)
        self.preview(lib.STATE_OUTDATED, standard=False)
        self.reconcile()
        data = self.dest.read_bytes()
        self.assertTrue(data.startswith(user))
        self.assertNotIn(b"git_revision", data)
        self.assertEqual(data.count(PROGRESS.encode()), 1)
        self.preview(lib.STATE_OK, standard=False)

    def test_edited_managed_advice_is_a_conflict_even_with_owner_override(self):
        self.reconcile()
        changed = self.dest.read_bytes().replace(b"git_revision", b"foreign") + OFF
        self.dest.write_bytes(changed)
        self.preview(lib.STATE_CONFLICT)
        self.assertEqual(self.reconcile()["global AGENTS.md"].state, lib.STATE_CONFLICT)
        self.assertEqual(self.dest.read_bytes(), changed)

    def test_update_dispatch_and_repeat_without_interaction(self):
        self.assertIn("setup_lib.py", bootstrap_core.REQUIRED_FILES)
        self.assertIn("setup_lib.py", ctl._CORE_REQUIRED_FILES)
        # Existing controlled block, two unrelated project roots and user files.
        old = lib._managed_agents_block(lib._managed_instructions_path(self.dest), tool_choice=False)
        self.manifest["managed_files"]["global AGENTS.md"] = lib._bootstrap_manifest_entry(self.dest, old)
        original = b"# Local\n" + old + b"\n## More\n"
        self.dest.write_bytes(original)
        for folder in ("project-a", "project-b"):
            (self.root / folder).mkdir()
            (self.root / folder / "AGENTS.md").write_bytes(b"# Project\n")
        dispatch, states = [], []

        def run(argv, **kwargs):
            if Path(argv[2]).name == "bootstrap_core.py":
                dispatch.append("bootstrap")
            else:
                self.assertEqual((Path(argv[2]).name, argv[3:]), ("toolchainctl.py", ["apply"]))
                dispatch.append("apply")
                states.append(self.reconcile()["global AGENTS.md"].state)
            return Mock(returncode=0)

        with patch.object(ctl, "_owned_installed_core", return_value={"fingerprint": "a" * 64}), \
                patch.object(ctl, "_resolve_update_sha", return_value="b" * 40), \
                patch.object(ctl, "_urlopen_bytes", return_value=b"fixture"), \
                patch.object(ctl, "_extract_update_archive", return_value=self.root), \
                patch.object(ctl.subprocess, "run", side_effect=run), \
                patch("builtins.input", side_effect=AssertionError("interactive")) as ask, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ctl.main(["update"]), 0)
            self.assertEqual(self.dest.read_bytes(), original)
            self.assertEqual(ctl.main(["update", "--apply"]), 0)
            first = self.dest.read_bytes()
            self.assertEqual(ctl.main(["update", "--apply"]), 0)
            self.assertEqual(self.dest.read_bytes(), first)
            ask.assert_not_called()
        self.assertEqual(dispatch, ["bootstrap", "bootstrap", "apply", "bootstrap", "apply"])
        self.assertEqual(states, [lib.STATE_CONFIGURED, lib.STATE_OK])
        self.assertEqual(first.count(TITLE.encode()), 1)
        self.assertEqual([p.read_bytes() for p in (self.root / "state").rglob("AGENTS.md")], [original])
        for folder in ("project-a", "project-b"):
            path = self.root / folder
            self.assertEqual(list(path.iterdir()), [path / "AGENTS.md"])
            self.assertEqual((path / "AGENTS.md").read_bytes(), b"# Project\n")
