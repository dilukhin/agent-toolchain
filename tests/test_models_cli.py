from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import setup_agent_inventory
import setup_agent_roles as roles
import setup_core
import setup_migration
from setup_lib import Reporter
from setup_manifest import load_manifest, save_manifest
import toolchainctl


class ModelsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "opencode.jsonc"
        self.state = self.root / "state"
        self.mp = self.state / "manifest.json"
        self.settings = setup_core.render_config(ROOT / "templates" / self.config.name, None)
        self.reconcile()
        self.file = self.root / "agents/code-reviewer.md"

    def reconcile(self, check=False, conflict=False):
        manifest, error, _ = load_manifest(self.mp)
        self.assertIsNone(error)
        reporter = Reporter()
        kwargs = dict(check=check, force=False, manifest=manifest, state_dir=self.state, reporter=reporter)
        updated = setup_migration.reconcile_opencode_config(
            destination=self.config, desired_data=self.settings, source_label="test", **kwargs)
        updated |= roles.reconcile_managed_role_templates(repo_root=ROOT, config_dir=self.root, **kwargs)
        self.assertEqual(reporter.has_conflict, conflict, reporter.results)
        if updated:
            self.assertFalse(check)
            save_manifest(self.mp, manifest)
        return updated

    def cli(self, *args, rc=0):
        out = io.StringIO()
        with mock.patch.object(toolchainctl, "prepare_state", return_value=(self.state, None, None)), \
                mock.patch.object(toolchainctl, "_default_paths", return_value={"config": self.root}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            actual = toolchainctl.main(["models", *args])
        self.assertEqual(actual, rc, out.getvalue())
        return out.getvalue()

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_read_only_and_three_modes(self):
        before = self.snapshot()
        self.assertIn("astra-reviewer", self.cli())
        self.assertEqual(before, self.snapshot())
        self.cli("set", "plan", "vendor/plan#high")
        self.cli("set", "default", "vendor/main")
        self.cli("set", "small_model", "vendor/helper")
        self.cli("set", "explore", "inherit")
        self.assertEqual(len(list((self.state / "backups").glob("*/OpenCode_config/opencode.jsonc"))), 4)
        self.assertFalse(self.reconcile())
        cfg = json.loads(self.config.read_bytes())
        self.assertNotIn("model", cfg["agent"]["explore"])
        self.assertEqual(cfg["agent"]["explore"]["permission"]["task"], "deny")
        self.assertEqual(cfg["model"], "vendor/main")
        self.assertEqual(cfg["small_model"], "vendor/helper")
        self.assertIn("vendor/plan#high", self.cli())
        before = self.snapshot()
        self.cli("set", "plan", "vendor/plan#high")
        self.cli("set", "default", "inherit", rc=2)
        self.cli("set", "plan", "unknown", rc=2)
        self.cli("set", "../x", "vendor/model", rc=2)
        self.assertEqual(before, self.snapshot())
        for role in ("plan", "explore", "default", "small_model"):
            self.cli("set", role, "recommended")
        self.assertFalse(self.reconcile())
        self.assertEqual(json.loads(self.config.read_bytes()), json.loads(self.settings))

    def test_explicit_pin_matching_recommendation(self):
        cfg = json.loads(self.settings)
        self.cli("set", "general", cfg["agent"]["general"]["model"])
        cfg["agent"]["general"]["model"] = "vendor/next"
        self.settings = json.dumps(cfg).encode()
        self.assertFalse(self.reconcile())
        self.assertNotIn(b"vendor/next", self.config.read_bytes())

    def test_manual_agent_model_only(self):
        before = self.file.read_bytes()
        new = roles.template_model(before, "vendor/reviewer#high")
        self.file.write_bytes(new)
        self.assertTrue(self.reconcile())
        self.assertFalse(self.reconcile())
        self.assertEqual(self.file.read_bytes(), new)
        self.cli("set", "code-reviewer", "inherit")
        self.assertFalse(self.reconcile())
        self.assertEqual(self.file.read_bytes(), roles.model_line(before)[1])
        self.cli("set", "code-reviewer", "recommended")
        self.assertEqual(self.file.read_bytes(), before)
        self.cli("set", "code-reviewer", "vendor/reviewer#high")
        self.assertEqual(self.file.read_bytes(), new)
        self.file.write_bytes(before + b"altered prompt")
        stable = self.snapshot()
        self.cli("set", "code-reviewer", "recommended", rc=2)
        self.assertFalse(self.reconcile(conflict=True))
        self.assertEqual(self.snapshot(), stable)

    def test_mixed_config_and_ambiguous_format(self):
        cfg = json.loads(self.settings)
        cfg["agents"] = {"plan": {"model": {"providerID": "other", "model": "plan", "variant": "high"}}}
        self.config.write_bytes(json.dumps(cfg).encode())
        before = self.snapshot()
        self.assertIn("other/plan#high", self.cli())
        summary, error = setup_agent_inventory._summarize_config_payload(self.config.read_bytes())
        self.assertIsNone(error)
        self.assertIn("other/plan#high", [s.get("model") for s in summary])
        self.assertIn("build", [s["name"] for s in summary])
        self.cli("set", "plan", "vendor/new", rc=2)
        self.assertEqual(before, self.snapshot())
        self.config.write_bytes(b"// user\n" + self.config.read_bytes())
        before = self.snapshot()
        self.cli("set", "build", "vendor/new", rc=2)
        self.assertEqual(before, self.snapshot())

    def test_no_loss_of_local_model_on_new_release(self):
        cfg = json.loads(self.settings)
        cfg["agent"]["general"]["model"] = "user/custom"
        del cfg["agent"]["explore"]["model"]
        self.config.write_bytes(json.dumps(cfg).encode())
        self.assertTrue(self.reconcile())
        self.assertFalse(self.reconcile())
        self.assertEqual(json.loads(self.config.read_bytes()), cfg)
