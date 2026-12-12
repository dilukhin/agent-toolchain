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
        self.root = Path(tmp.name)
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
