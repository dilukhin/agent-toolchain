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

    def test_advice_no_request_without_confirmation_or_candidate(self):
        from setup_model_advice import _request
        current = json.loads(self.settings)["model"]
        before = self.snapshot()
        with mock.patch("setup_model_advice._interactive", return_value=True), \
                mock.patch("setup_model_advice._catalog", return_value={"available": [current]}) as cache, \
                mock.patch("setup_model_advice._request", autospec=_request) as send, \
                mock.patch("builtins.input", return_value="") as answer:
            self.assertIn("нет новых версий", self.cli("advise"))
            answer.assert_not_called()
            cache.return_value["available"].append("openai/gpt-6.3-astra")
            output = self.cli("advise")
            self.assertIn("расходы", output)
            self.assertIn("Запрос не отправлен", output)
            answer.side_effect = EOFError()
            self.assertIn("Запрос не отправлен", self.cli("advise"))
            send.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_advice_respects_local_assignments_and_applies_one_choice(self):
        self.cli("set", "default", "openai/gpt-6.2-sol")
        self.cli("set", "plan", "inherit")
        self.cli("set", "build", "openai/gpt-6-sol")
        self.cli("set", "code-worker", "other/private")
        choices = ["openai/gpt-6.2-sol", "openai/gpt-6.3-astra", "openai/gpt-6.1-luna"]
        reply = json.dumps({"proposals": [
            {"role": "astra-reviewer", "model": choices[1], "reason": "Проверить качество ревью"},
            {"role": "test-runner", "model": choices[2], "reason": "Сравнить время проверки"},
        ]})
        before = self.snapshot()
        with mock.patch("setup_model_advice._interactive", return_value=True), \
                mock.patch("setup_model_advice._catalog", return_value={"available": choices}), \
                mock.patch("setup_model_advice._request", return_value=reply) as send, \
                mock.patch("builtins.input", side_effect=["да", "", "y", "2", "д", "1"]):
            self.assertIn("Назначения не изменены", self.cli("advise"))
            self.assertEqual(self.snapshot(), before)
            _, executor, options, _ = send.call_args.args
            self.assertEqual(executor, choices[0])
            self.assertFalse(set(options) & {"default", "plan", "build", "code-worker"})
            self.assertNotIn("private", json.dumps(options))
            self.assertIn("Назначение сохранено", self.cli("advise"))
            self.assertEqual(self.config.read_bytes(), before[self.config])
            self.assertIn(choices[2], (self.root / "agents/test-runner.md").read_text(encoding="utf-8"))
            send.return_value = json.dumps({"proposals": json.loads(reply)["proposals"][:1]})
            self.assertIn("Назначение сохранено", self.cli("advise"))
            self.assertEqual(send.call_count, 3)
        data = json.loads(self.config.read_bytes())
        self.assertEqual(data["agent"]["astra-reviewer"]["model"], choices[1])
        self.assertEqual(data["model"], choices[0])
        self.assertNotIn("model", data["agent"]["plan"])
        self.assertFalse(self.reconcile())

    def test_advice_rechecks_before_sending_and_before_saving(self):
        model = "openai/gpt-6.3-astra"
        reply = json.dumps({"proposals": [{"role": "astra-reviewer", "model": model, "reason": "Сравнить"}]})
        choices = [json.loads(self.settings)["model"], model]
        original = self.config.read_bytes()
        original_file = self.file.read_bytes()
        def edit(*_):
            self.config.write_bytes(original + b"\n")
            return "yes"
        def second_answer(*_):
            self.file.write_bytes(original_file + b"changed")
            return "1"
        with mock.patch("setup_model_advice._interactive", return_value=True), \
                mock.patch("setup_model_advice._catalog", return_value={"available": choices}), \
                mock.patch("setup_model_advice._request", return_value=reply) as send:
            with mock.patch("builtins.input", side_effect=edit):
                self.assertIn("изменились", self.cli("advise", rc=2))
                send.assert_not_called()
            self.assertEqual(self.config.read_bytes(), original + b"\n")
            self.config.write_bytes(original)
            with mock.patch("setup_model_advice._answer", side_effect=lambda q: "д" if "Отправить" in q else second_answer()):
                self.cli("advise", rc=2)
                send.assert_called_once()
            self.assertEqual(self.config.read_bytes(), original)
            self.assertEqual(self.file.read_bytes(), original_file + b"changed")
