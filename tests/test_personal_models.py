"""Upgrade an installed v1 routing record without taking ownership of personal choices."""
import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import setup_core
import setup_migration as migration
import toolchainctl
from setup_lib import Reporter, STATE_CONFLICT, STATE_OK, STATE_OUTDATED
from setup_manifest import empty_manifest, load_manifest, save_manifest


class PersonalModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Match the canonical config directory used by setup_core on Windows.
        self.root = Path(tmp.name).resolve()
        self.config = self.root / "opencode.jsonc"
        self.state = self.root / "state"
        self.manifest = empty_manifest()
        self.desired = json.loads(setup_core.render_config(
            ROOT / "templates" / "opencode.jsonc", self.root / "key.txt"))
        self.assertTrue(self.run_setup()[0])
        self.assertEqual(self.record["mode"], "semantic-paths-v1")
        self.assertEqual(len(self.record["managed_paths"]), 20)
        self.data = json.loads(self.config.read_bytes())
        self.data["model"] = "openai/gpt-6.2-sol"
        for name in ("build", "plan"):
            del self.data["agent"][name]
        self.write()

    @property
    def record(self):
        return self.manifest["managed_files"]["OpenCode config"]

    def write(self):
        self.config.write_bytes(json.dumps(self.data, indent=2).encode())

    def run_setup(self, check=False, force=False):
        reporter = Reporter()
        changed = migration.reconcile_opencode_config(
            destination=self.config, desired_data=json.dumps(self.desired).encode(),
            source_label="test", manifest=self.manifest, reporter=reporter,
            check=check, force=force, state_dir=self.state)
        return changed, reporter.results[-1].state

    def test_upgrade_roundtrip_with_comments_and_no_rewrites(self):
        data = b"// local\r\n" + self.config.read_bytes().replace(b"\n", b"\r\n")
        self.config.write_bytes(data)
        before = copy.deepcopy(self.manifest)
        self.assertEqual(self.run_setup(check=True), (False, STATE_OUTDATED))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.manifest, before)
        self.assertTrue(self.run_setup()[0])
        self.assertEqual(len(self.record["managed_paths"]), 17)
        self.assertEqual(self.record["local_model_paths"], ["/agent/build/model", "/agent/plan/model", "/model"])
        self.assertEqual(self.record["mode"], "semantic-paths-v2")
        self.assertNotIn("gpt-6.2", json.dumps(self.record))
        saved = self.state / "manifest.json"
        save_manifest(saved, self.manifest)
        self.manifest, error, _ = load_manifest(saved)
        self.assertIsNone(error)
        before = copy.deepcopy(self.manifest)
        for check in (True, False, True):
            self.assertEqual(self.run_setup(check=check), (False, STATE_OK))
        self.assertEqual(self.manifest, before)
        self.assertEqual(self.config.read_bytes(), data)
        self.assertFalse((self.state / "backups").exists())

    def test_release_match_then_change_force_and_sibling(self):
        self.data["agent"]["plan"] = {"user": True}
        self.write()
        self.desired["model"] = self.data["model"]
        self.assertTrue(self.run_setup(force=True)[0])
        self.desired["model"] = "vendor/next"
        self.desired["agent"]["general"]["model"] = "vendor/next"
        self.data["agent"]["build"] = {"model": "vendor/build#high"}
        self.write()
        self.assertTrue(self.run_setup(force=True)[0])
        self.data["agent"]["general"]["model"] = "vendor/next"
        self.assertEqual(json.loads(self.config.read_bytes()), self.data)
        self.assertEqual(self.run_setup(), (False, STATE_OK))

    def test_diff_and_labels_preserve_legacy_record(self):
        path = self.state / "manifest.json"
        save_manifest(path, self.manifest)
        before = (path.read_bytes(), self.config.read_bytes())
        out = io.StringIO()
        with mock.patch.object(toolchainctl, "prepare_state", return_value=(self.state, None, None)), \
                mock.patch.object(toolchainctl, "_default_paths", return_value={"config": self.root}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(toolchainctl._run_diff(toolchainctl.build_parser().parse_args(
                ["diff", "opencode-config"])), 0)
            self.assertEqual(toolchainctl._reconcile_routerai_model_labels(self.state, check=True), 0)
        self.assertIn("/agent/build/model", out.getvalue())
        self.assertNotIn("--force", out.getvalue())
        self.assertIn("semantic diff отсутствует", out.getvalue())
        self.assertEqual((path.read_bytes(), self.config.read_bytes()), before)

    def test_block_ambiguous_edits(self):
        for edit in ("agent", "model", "type", "parent", "permission", "duplicate", "missing", "hash"):
            with self.subTest(edit=edit):
                variant = copy.deepcopy(self.data)
                if edit in ("agent", "model"):
                    del variant[edit]
                elif edit == "type":
                    variant["model"] = 42
                elif edit == "parent":
                    variant["agent"]["build"] = None
                elif edit == "permission":
                    variant["agent"]["explore"]["permission"] = {"*": "allow"}
                elif edit == "hash":
                    self.record["managed_paths"]["/model"] = "broken"
                raw = json.dumps(variant).encode()
                if edit == "duplicate":
                    raw = b'{"model":"x/y",' + raw[1:]
                self.config.write_bytes(raw)
                if edit == "missing":
                    self.config.unlink()
                before = copy.deepcopy(self.manifest)
                self.assertEqual(self.run_setup(), (False, STATE_CONFLICT))
                self.assertEqual(self.manifest, before)
                self.assertEqual(self.config.read_bytes() if self.config.exists() else None,
                                 None if edit == "missing" else raw)

    def test_bad_exception_list_and_concurrent_edit(self):
        original = migration._semantic_record

        def edit(**kwargs):
            self.config.write_bytes(b"{}")
            return original(**kwargs)

        with mock.patch.object(migration, "_semantic_record", side_effect=edit):
            self.assertEqual(self.run_setup(), (False, STATE_CONFLICT))
        self.assertEqual(self.config.read_bytes(), b"{}")
        self.write()
        self.assertTrue(self.run_setup()[0])
        for bad in ([], ["/agent/explore/permission"], ["/model", "/model"], ["/model"]):
            self.record["local_model_paths"] = bad
            self.assertEqual(self.run_setup(force=True), (False, STATE_CONFLICT))

    def core(self, *args, during_npm=None, expected=2):
        paths = {name: self.root / name for name in ("skills", "credential", "stash", "projects")}
        paths["config"] = self.root
        output = io.StringIO()
        with mock.patch.object(toolchainctl, "prepare_state", return_value=(self.state, None, None)), \
                mock.patch.object(toolchainctl, "_default_paths", return_value=paths), \
                mock.patch.object(toolchainctl, "_managed_phase", return_value=0), \
                mock.patch.object(toolchainctl, "_reconcile_routerai_model_labels", return_value=0), \
                mock.patch.object(setup_core, "reconcile_npm", side_effect=during_npm) as npm, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(toolchainctl.main(list(args)), expected, output.getvalue())
        return npm, output.getvalue()

    def prepare_core(self):
        (self.root / "key.txt").write_bytes(b"fixture")
        mp = self.state / "manifest.json"
        save_manifest(mp, self.manifest)
        return mp

    def test_conflict_stops_plugin_and_roles_but_check_still_inspects_npm(self):
        mp = self.prepare_core()
        self.data["autoupdate"] = not self.data["autoupdate"]
        self.write()
        before = self.config.read_bytes(), mp.read_bytes()
        inspected, _ = self.core("check")
        self.assertTrue(inspected.call_args.args[3])
        npm, report = self.core("apply")
        npm.assert_not_called()
        self.assertIn("/autoupdate", report)
        self.assertIn("OpenCode plugin", report)
        self.assertFalse((self.root / "agents").exists())
        self.assertEqual((self.config.read_bytes(), mp.read_bytes()), before)
        self.data["autoupdate"] = self.desired["autoupdate"]
        self.write()
        original = self.config.read_bytes()
        for _ in range(2):
            npm, _ = self.core("apply", expected=0)
            self.assertFalse(npm.call_args.args[3])
            self.assertEqual(self.config.read_bytes(), original)
        record = load_manifest(mp)[0]["managed_files"]["OpenCode config"]
        self.assertEqual(len(record["local_model_paths"]), 3)

    def test_npm_must_not_run_on_invalid_json_even_with_force(self):
        mp = self.prepare_core()
        before = mp.read_bytes()
        self.config.write_bytes(b"{")
        npm, _ = self.core("apply", "--force")
        npm.assert_not_called()
        self.assertEqual(mp.read_bytes(), before)
        self.assertEqual(self.config.read_bytes(), b"{")

    def test_concurrent_edit_during_npm_preserved_without_registering_roles(self):
        mp = self.prepare_core()
        before = mp.read_bytes()
        changed = self.config.read_bytes() + b"\n"
        npm, _ = self.core("apply", during_npm=lambda *_: self.config.write_bytes(changed))
        npm.assert_called_once()
        self.assertEqual(mp.read_bytes(), before)
        self.assertEqual(self.config.read_bytes(), changed)
        self.assertFalse((self.root / "agents").exists())

    def test_package_failure_stops_configuration_and_roles(self):
        mp = self.prepare_core()
        original = self.config.read_bytes(), mp.read_bytes()
        def fail(_directory, _config, reporter, *_):
            reporter.add("OpenCode plugin", STATE_CONFLICT, "fixture")
        npm, report = self.core("apply", during_npm=fail)
        npm.assert_called_once()
        self.assertIn("ошибку установки пакетов", report)
        self.assertEqual((self.config.read_bytes(), mp.read_bytes()), original)
        self.assertFalse((self.root / "agents").exists())

    def test_manifest_change_during_npm_stops_publication(self):
        mp = self.prepare_core()
        original = self.config.read_bytes()
        other = empty_manifest()
        npm, _ = self.core("apply", during_npm=lambda *_: save_manifest(mp, other))
        npm.assert_called_once()
        self.assertEqual(load_manifest(mp)[0], other)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse((self.root / "agents").exists())

    def test_link_to_configuration_stops_npm_even_with_force(self):
        self.prepare_core()
        other = self.root / "other.jsonc"
        self.config.rename(other)
        original = other.read_bytes()
        try:
            self.config.symlink_to(other)
        except OSError:
            self.skipTest("symlink not available")
        npm, _ = self.core("apply", "--force")
        npm.assert_not_called()
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(other.read_bytes(), original)

    def test_missing_key_after_npm_does_not_publish_stale_reference(self):
        mp = self.prepare_core()
        original = self.config.read_bytes(), mp.read_bytes()
        npm, _ = self.core("apply", during_npm=lambda *_: (self.root / "key.txt").unlink())
        npm.assert_called_once()
        self.assertEqual((self.config.read_bytes(), mp.read_bytes()), original)
        self.assertFalse((self.root / "agents").exists())
