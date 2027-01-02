"""Переключение двух подготовленных выпусков ssh_relay без сети и установки (#176)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import setup_managed_tools as managed
from setup_tools import parse_tool_specs, resolve_tool_specs

ROOT = Path(__file__).resolve().parents[1]
NAME = "ssh_relay"


class RelayReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="relay switch ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.manifest = {"managed_tools": {"neighbor": {"unchanged": True}}}
        env = mock.patch.dict(os.environ, {
            "AGENT_TOOLCHAIN_DATA_DIR": str(self.root / "data"),
            "AGENT_TOOLCHAIN_BIN_DIR": str(self.bin),
            "PATH": str(self.bin),
        })
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(managed.data_root(), self.root / "data")
        self.assertEqual(managed.public_bin_dir(), self.bin)

        configuration = json.loads((ROOT / "config_data.json").read_text(encoding="utf-8"))
        specs, error = parse_tool_specs(configuration["managed_environment"])
        self.assertIsNone(error)
        self.old = self.prepare(specs[NAME], "1" * 40)
        self.new = self.prepare(specs[NAME], "2" * 40)
        self.public = self.bin / ("ssh_relay.cmd" if os.name == "nt" else NAME)
        self.assertTrue(self.reconcile(self.old))
        self.selected(self.old)
        self.original = copy.deepcopy(self.manifest)

    def prepare(self, declaration, ref):
        with mock.patch("setup_tools._resolve_github_branch", return_value=ref):
            specs, error = resolve_tool_specs({NAME: declaration})
        self.assertIsNone(error)
        spec = specs[NAME]
        self.assertEqual(spec.ref, ref)
        target = self.target(spec)
        target.parent.mkdir(parents=True)
        target.write_bytes(ref.encode("ascii"))
        target.chmod(0o700)
        managed._marker_path(managed._release_dir(spec)).write_text(
            json.dumps(managed._marker_payload(spec)), encoding="utf-8")
        return spec

    def target(self, spec):
        return managed._venv_command(managed._release_dir(spec) / "venv", NAME)

    def selected(self, spec):
        target = self.target(spec)
        if os.name == "nt":
            self.assertEqual(self.public.read_bytes(), managed._render_windows_entrypoint(spec, target))
        else:
            self.assertTrue(self.public.is_symlink())
            self.assertEqual(self.public.resolve(strict=True), target)
        for version in (self.old, self.new):
            self.assertEqual(self.target(version).read_bytes(), version.ref.encode("ascii"))
            self.assertTrue(managed._owned_release(managed._release_dir(version), version))
        self.assertEqual(self.manifest["managed_tools"]["neighbor"], {"unchanged": True})

    def reconcile(self, spec, *, check=False, healthy=True):
        # Заглушки выпусков не исполняются. Проверяем выбор пути и каждый вызов проверки.
        reporter = managed.Reporter()
        with mock.patch.object(managed, "_install_release", side_effect=AssertionError("Установка")), \
                mock.patch.object(managed, "run", return_value=subprocess.CompletedProcess(
                    [], 0 if healthy else 1, "fixture", "")) as run:
            changed = managed.reconcile_python_tool(
                spec, sys.executable, reporter, check=check, skip_install=False, manifest=self.manifest)
        commands = [mock.call([str(self.target(spec)), *test.argv[1:]]) for test in spec.health_contract]
        self.assertTrue(commands)
        self.assertEqual(run.call_args_list, commands if healthy else commands[:1])
        self.assertEqual(any(row.state in {managed.STATE_CONFLICT, managed.STATE_FAILED}
                             for row in reporter.results), not healthy)
        return changed

    def test_preview_activation_and_return(self):
        self.assertFalse(self.reconcile(self.new, check=True))
        self.assertEqual(self.manifest, self.original)
        self.selected(self.old)
        # Отдельный читатель уже использует предыдущий выпуск. Повторно открываем и по пути.
        with self.target(self.old).open("rb") as reader:
            self.assertTrue(self.reconcile(self.new))
            self.selected(self.new)
            self.assertEqual(reader.read(), self.old.ref.encode("ascii"))
            self.assertEqual(self.manifest["managed_tools"][NAME]["source_ref"], self.new.ref)
        self.assertFalse(self.reconcile(self.new))
        self.assertTrue(self.reconcile(self.old))
        self.selected(self.old)
        self.assertEqual(self.manifest, self.original)

    def test_failed_health_keeps_current_command(self):
        self.assertFalse(self.reconcile(self.new, healthy=False))
        self.selected(self.old)
        self.assertEqual(self.manifest, self.original)

    def test_restart_after_switch_before_record(self):
        with mock.patch.object(managed, "_manifest_record", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.reconcile(self.new)
        self.selected(self.new)
        self.assertEqual(self.manifest, self.original)
        # Имитация нового запуска с прежней сохранённой записью. Повторяем только ту же цель.
        self.manifest = json.loads(json.dumps(self.original))
        self.assertFalse(self.reconcile(self.new, check=True))
        self.assertEqual(self.manifest, self.original)
        self.assertTrue(self.reconcile(self.new))
        self.selected(self.new)
        self.assertEqual(self.manifest["managed_tools"][NAME]["source_ref"], self.new.ref)
        self.assertFalse(self.reconcile(self.new))


if __name__ == "__main__":
    unittest.main()
