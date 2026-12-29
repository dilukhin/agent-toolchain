"""Проверки публикации и работы консольных команд без пакетной оболочки."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import shutil
import tarfile
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bootstrap_core as bootstrap
import setup_managed_tools as managed
from setup_lib import Reporter
from setup_tools import parse_tool_specs


class ImageTests(unittest.TestCase):
    def test_exact_arguments_and_interpreter(self):
        target = Path("C:/тест программы/工具.py")
        with patch.object(bootstrap, "_console_stub", return_value=b"MZ"):
            image = bootstrap.windows_console([sys.executable, "-B", str(target)])
            self.assertEqual(image, bootstrap.windows_console([sys.executable, "-B", str(target)]))
        with zipfile.ZipFile(io.BytesIO(image)) as archive:
            code = archive.read("__main__.py")
        args = ["a b", 'a"b', "c\\", "", "&", "%PATH%"]
        with patch.object(sys, "argv", ["safe.exe", *args]), patch("signal.signal"), \
                patch("subprocess.call", return_value=37) as run, self.assertRaises(SystemExit) as result:
            exec(compile(code, "<launcher>", "exec"), {})
        self.assertEqual(result.exception.code, 37)
        run.assert_called_once_with([sys.executable, "-B", str(target), *args])


# Участник изолированной консоли сам посылает событие своей группе.
# При ошибке изоляции запрещено затрагивать консоль, в которой запущен CI.
PROBE = """
import ctypes, os, signal, sys, time
from pathlib import Path
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
pids = (ctypes.c_ulong * 32)()
count = kernel.GetConsoleProcessList(pids, len(pids))
if not (0 < count <= len(pids)) or int(os.environ["TEST_PARENT"]) in pids[:count]:
    raise RuntimeError("Консоль не изолирована")
seen = []
signal.signal(signal.SIGINT, lambda *_: seen.append(1))
if not kernel.GenerateConsoleCtrlEvent(signal.CTRL_C_EVENT, 0):
    raise ctypes.WinError(ctypes.get_last_error())
deadline = time.monotonic() + 5
while not seen and time.monotonic() < deadline:
    time.sleep(.025)
time.sleep(.15)
Path("done").write_text(str(len(seen)))
sys.exit(37)
"""


@unittest.skipUnless(os.name == "nt", "Нужна консоль Windows")
class WindowsConsoleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="console 199 ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.core = self.root / "core"
        self.core.mkdir()
        env = patch.dict(os.environ, {"AGENT_TOOLCHAIN_BIN_DIR": str(self.bin),
                                      "TEST_PARENT": str(os.getpid()),
                                      "PATH": str(self.bin) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)
        config = json.loads((ROOT / "config_data.json").read_text(encoding="utf-8"))
        self.specs, error = parse_tool_specs(config["managed_environment"])
        self.assertIsNone(error)

    def test_standard_npm_codex_receives_control_event_without_a_question(self):
        npm = shutil.which("npm")
        self.assertIsNotNone(npm)
        archive = self.root / "fixture.tgz"
        package = {"name": "@openai/codex", "version": "0.0.1", "bin": {"codex": "bin/codex.js"}}
        fixture = b"""#!/usr/bin/env node
const fs = require('node:fs');
const { spawn } = require('node:child_process');
fs.writeFileSync('arguments.json', JSON.stringify(process.argv.slice(2)));
process.on('SIGINT', () => {});
spawn(process.env.PROBE_PYTHON, ['event.py'], {stdio:'inherit'})
  .on('exit', status => { process.exitCode = status; });
"""
        with tarfile.open(archive, "w:gz") as out:
            for name, content in (("bin/codex.js", fixture),
                                  ("package.json", json.dumps(package).encode())):
                entry = tarfile.TarInfo("package/" + name)
                entry.size = len(content)
                out.addfile(entry, io.BytesIO(content))
        subprocess.run([npm, "install", "-g", "--prefix", str(self.bin), "--ignore-scripts",
                        "--offline", "--no-audit", "--no-fund", str(archive)], cwd=self.root, timeout=30, check=True)
        path = self.bin / "codex.cmd"
        original = path.read_bytes()
        (self.root / "event.py").write_text(PROBE, encoding="utf-8")
        script = self.root / "proxy.py"
        script.write_text(
            "import sys, os\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from pathlib import Path\n"
            "from types import SimpleNamespace as Record\n"
            "import proxy_tools as proxy\n"
            "proxy._show_routerai_status = lambda: None\n"
            "proxy.load_cache = lambda: {}\n"
            f"inventory = Record(active=Record(canonical_path=Path({str(path)!r})))\n"
            "sys.exit(proxy._launch_with_proxy('codex', sys.argv[1:], dict(os.environ), False, inventory))\n",
            encoding="utf-8")
        public = self.bin / "codex-proxied.exe"
        public.write_bytes(bootstrap.windows_console([sys.executable, str(script)]))
        with subprocess.Popen([str(public), "exec", "two words"], cwd=self.root, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env={**os.environ, "PROBE_PYTHON": sys.executable},
                              creationflags=subprocess.CREATE_NEW_CONSOLE) as child:
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
            output = child.stdout.read()
            self.assertNotIn(b"Y/N", output)
            self.assertNotIn(b"Y(", output)
            self.assertNotIn(b"KeyboardInterrupt", output)
            self.assertEqual((self.root / "done").read_text(), "1")
            self.assertEqual(json.loads((self.root / "arguments.json").read_bytes()), ["exec", "two words"])
            self.assertEqual(path.read_bytes(), original)

    def test_old_opencode_cmd_first_in_path_remains_owned_until_switch(self):
        spec = self.specs["proxy-tools"]
        legacy = self.bin / "opencode.cmd"
        old = self.root / "old" / "opencode.py"
        target = self.root / "next" / "opencode.py"
        vendor = self.root / "external" / "opencode.exe"
        legacy.write_bytes(managed._render_windows_entrypoint(spec, old))
        previous = {"entrypoints": {"opencode": {"public_path": str(legacy), "target": str(old)}}}
        manifest = {"managed_tools": {spec.name: previous}}
        with patch("setup_inventory.raw_opencode_target", return_value=(vendor, [str(vendor)])), \
                patch("opencode_legacy.reconcile_installation", return_value=False):
            self.assertTrue(managed._check_opencode_guard(spec, target, Reporter(), False, manifest))
            self.assertEqual(managed._reconcile_entrypoint(spec, "opencode", target, previous, Reporter(), False),
                             (True, True))
            self.assertEqual(Path(shutil.which("opencode")).resolve(), self.bin / "opencode.exe")
            self.assertFalse(legacy.exists())

    def test_interrupted_migration_and_newer_release(self):
        from dataclasses import replace
        with patch.object(managed, "data_root", return_value=self.root):
            spec = replace(self.specs["agent-safe"], ref="b" * 40)
            release = managed._release_dir(spec)
            target = managed._venv_command(release / "venv", "safe")
            target.parent.mkdir(parents=True)
            target.write_bytes(b"synthetic fixture")
            marker = managed._marker_path(release)
            marker.write_text(json.dumps(managed._marker_payload(spec)))
            public = self.bin / "safe.exe"
            public.write_bytes(managed._windows_image(spec, target))
            newer = replace(spec, ref="c" * 40)
            second = managed._venv_command(managed._release_dir(newer) / "venv", "safe")
            self.assertEqual(managed._reconcile_entrypoint(newer, "safe", second, None, Reporter(), False),
                             (True, True))
            self.assertEqual(public.read_bytes(), managed._windows_image(newer, second))
            marker.unlink()
            self.assertFalse(managed._interrupted_publication(newer, "safe", managed._windows_image(spec, target)))

    def test_legacy_replaced_during_upgrade_is_retained(self):
        spec = self.specs["agent-safe"]
        legacy = self.bin / "safe.cmd"
        target = Path(sys.executable)
        previous = {"entrypoints": {"safe": {"public_path": str(legacy), "target": str(target)}}}
        legacy.write_bytes(managed._render_windows_entrypoint(spec, target))
        rename = Path.rename

        def swap(path, destination):
            if path == legacy:
                path.write_bytes(b"edited")
            return rename(path, destination)

        with patch.object(Path, "rename", swap):
            self.assertEqual(managed._reconcile_entrypoint(spec, "safe", target, previous, Reporter(), False),
                             (False, False))
        self.assertEqual(legacy.read_bytes(), b"edited")

    def test_control_event_once_for_each_public_name(self):
        probe = self.core / "toolchainctl.py"
        probe.write_text(PROBE, encoding="utf-8")
        bootstrap._publish_entrypoint(self.core)
        commands = ["toolchainctl"]
        for spec in self.specs.values():
            for command in spec.entrypoints:
                # Здесь проверяем общий посредник, не выполняя настоящих операций.
                target = probe
                if spec.runtime != "python-builtin":
                    target = self.core / (command + ".exe")
                    target.write_bytes(bootstrap.windows_console([sys.executable, str(probe)]))
                result = managed._reconcile_entrypoint(spec, command, target, None, Reporter(), False)
                self.assertEqual(result, (True, True))
                commands.append(command)
        done = self.root / "done"
        for command in commands:
            for shell in ([], [os.environ["COMSPEC"], "/d", "/c"], ["powershell.exe", "-NoProfile", "-Command"]):
                with self.subTest(command=command, shell=shell):
                    invocation = [*shell, command] if shell else [str(self.bin / (command + ".exe"))]
                    done.unlink(missing_ok=True)
                    with subprocess.Popen(invocation, cwd=self.root, stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          creationflags=subprocess.CREATE_NEW_CONSOLE) as child:
                        # Ввод остаётся открытым, пока оболочка сама не завершится.
                        try:
                            child.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            raise
                        out = child.stdout.read()
                        if not shell:
                            self.assertEqual(child.returncode, 37, out)
                        self.assertNotIn(b"Y/N", out)
                        self.assertNotIn(b"Y(", out)
                        self.assertTrue(done.exists(), out)
                        self.assertEqual(done.read_text(), "1", out)

    def test_update_from_active_toolchainctl_and_io(self):
        script = self.core / "toolchainctl.py"
        script.write_text(
            "import json,sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import bootstrap_core as b\n"
            "assert not b._publish_entrypoint(b.Path(__file__).parent)\n"
            "print(json.dumps([*sys.argv[1:], input()]))\n"
            "print('stderr', file=sys.stderr)\n"
            "sys.exit(31)\n", encoding="utf-8")
        legacy = self.bin / "toolchainctl.cmd"
        legacy.write_bytes(bootstrap._script_bytes(self.core, windows=True))
        self.assertTrue(bootstrap._publish_entrypoint(self.core))
        public = bootstrap._entrypoint_path()
        before = public.stat().st_mtime_ns
        args = ["слово", "a b", "", 'a"b', "a\\", "%PATH%"]
        cp = subprocess.run([str(public), *args], input="ввод\n", capture_output=True,
                            timeout=15, encoding="utf-8")
        self.assertEqual(cp.returncode, 31, cp.stderr)
        self.assertEqual(json.loads(cp.stdout), args + ["ввод"])
        self.assertEqual(cp.stderr.strip(), "stderr")
        self.assertEqual(public.stat().st_mtime_ns, before)
        script.write_text("print('new')\n", encoding="utf-8")
        self.assertEqual(subprocess.check_output([str(public)], timeout=15).strip(), b"new")

    def test_upgrade_check_conflicts_and_resume(self):
        spec = self.specs["agent-safe"]
        target = Path(sys.executable)
        legacy, public = self.bin / "safe.cmd", self.bin / "safe.exe"
        previous = {"entrypoints": {"safe": {"public_path": str(legacy), "target": str(target)}}}
        def publish(check=False):
            return managed._reconcile_entrypoint(spec, "safe", target, previous, Reporter(), check)
        for suffix in (".ps1", ".exe", ".cmd", ".bat", ".com"):
            conflict = public.with_suffix(suffix)
            conflict.write_bytes(b"foreign")
            self.assertEqual(publish(), (False, False))
            self.assertEqual(conflict.read_bytes(), b"foreign")
            conflict.unlink()
        legacy.write_bytes(managed._render_windows_entrypoint(spec, target, legacy_bom=True))
        self.assertEqual(publish(True), (False, False))
        self.assertFalse(public.exists())
        self.assertTrue(legacy.exists())
        public.write_bytes(managed._windows_image(spec, target))
        self.assertEqual(publish(), (True, True))
        self.assertFalse(legacy.exists())
        self.assertEqual(publish(), (True, False))
        previous["entrypoints"]["safe"]["public_path"] = str(public)
        self.assertTrue(managed._current_entrypoint_is_owned(spec, "safe", public, previous))
        public.write_bytes(public.read_bytes() + b"changed")
        self.assertEqual(publish(), (False, False))
        self.assertTrue(public.read_bytes().endswith(b"changed"))
