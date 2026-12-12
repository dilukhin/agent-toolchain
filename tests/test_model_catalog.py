from __future__ import annotations

import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import proxy_tools
import setup_model_catalog as catalog
import toolchainctl


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "opencode-models.json"
        patcher = mock.patch.object(catalog, "cache_path", return_value=self.root / "updates.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.routes = {"default": "openai/gpt-6.2-sol", "review": "openai/gpt-6-astra"}

    def refresh(self, *models):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(catalog, "_query", return_value=set(models)):
            catalog.refresh_models(self.routes)
        return out.getvalue()

    def test_numeric_successors_only_and_once(self):
        current = "openai/gpt-6.2-sol"
        astra = "openai/gpt-6.3-astra"
        first = self.refresh(current, astra, "other/gpt-8-sol", "openai/gpt-6.1-sol")
        self.assertIn(astra, first)
        self.assertNotIn(current, first)
        self.assertNotIn("other", self.cache.read_text())
        self.assertEqual(self.refresh(current), "")
        self.assertEqual(self.refresh(astra, current), "")
        new = self.refresh(astra, "openai/gpt-6.10-sol", "openai/gpt-6.9-sol")
        self.assertIn("6.10-sol", new)
        self.assertNotIn("6.9-sol", new)
        self.assertNotIn(astra, new)
        self.assertEqual(self.routes["default"], current)

    def test_read_only_offline_and_corrupt_state(self):
        with mock.patch.object(catalog, "_query", side_effect=AssertionError), contextlib.redirect_stdout(io.StringIO()):
            catalog.show_models(self.routes)
        self.assertFalse(self.cache.exists())
        self.refresh("openai/gpt-6.3-sol")
        previous = self.cache.read_bytes()
        for error in [ValueError("private"), OSError("private"), subprocess.TimeoutExpired("private", 1)]:
            out = io.StringIO()
            with mock.patch.object(catalog, "_query", side_effect=error), contextlib.redirect_stdout(out):
                catalog.refresh_models(self.routes)
            self.assertNotIn("private", out.getvalue())
            self.assertEqual(previous, self.cache.read_bytes())
        self.assertIn("Не удалось", self.refresh())
        self.assertEqual(previous, self.cache.read_bytes())
        self.cache.write_bytes(b'{"other":true}')
        self.assertIn("Не удалось", self.refresh("openai/gpt-6.5-astra"))
        self.assertEqual(self.cache.read_bytes(), b'{"other":true}')

    def test_no_direct_fallback(self):
        with mock.patch.object(proxy_tools, "project_probe_environment", side_effect=OSError), \
                mock.patch.object(subprocess, "run") as run:
            with self.assertRaises(OSError):
                catalog._query()
            run.assert_not_called()

    def test_verified_command_has_private_server_and_no_project(self):
        env = {"OPENCODE_CONFIG_CONTENT": "private", "HTTPS_PROXY": "local"}
        def invoke(argv, **kwargs):
            self.assertNotIn("OPENCODE_CONFIG_CONTENT", kwargs["env"])
            self.assertEqual(kwargs["env"]["HTTPS_PROXY"], "local")
            self.assertNotEqual(Path(kwargs["cwd"]), Path.cwd())
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, stdout=b"2.4.6")
            self.assertEqual(argv, ["verified", "--standalone", "models"])
            kwargs["stdout"].write(b"openai/gpt-6.3-astra\r\n")
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(proxy_tools, "project_probe_environment", return_value=contextlib.nullcontext(env)), \
                mock.patch("setup_inventory.guarded_opencode_target", return_value=(None, ["verified"])), \
                mock.patch.object(subprocess, "run", side_effect=invoke):
            self.assertEqual(catalog._query(), {"openai/gpt-6.3-astra"})

    def test_models_independent_of_cli_metadata(self):
        with mock.patch.object(catalog, "refresh_models") as probe, \
                mock.patch.object(toolchainctl, "refresh", side_effect=OSError), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(toolchainctl._updates_phase(mock.Mock(updates_command="refresh")), 0)
        probe.assert_called_once_with(toolchainctl.setup_models.recommendations())

    def test_update_apply_requests_probe_only_after_bootstrap(self):
        with mock.patch.object(toolchainctl, "_owned_installed_core", return_value={"fingerprint": "a" * 64}), \
                mock.patch.object(toolchainctl, "_resolve_update_sha", return_value="b" * 40), \
                mock.patch.object(toolchainctl, "_urlopen_bytes", return_value=b"fixture"), \
                mock.patch.object(toolchainctl, "_extract_update_archive", return_value=Path("fixture")), \
                mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=0)) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(toolchainctl._run_self_update(apply_after=True), 0)
            self.assertEqual(run.call_args.args[0][-1], "apply")
            self.assertEqual(run.call_args.kwargs["env"]["AGENT_TOOLCHAIN_REFRESH_MODELS"], "1")
