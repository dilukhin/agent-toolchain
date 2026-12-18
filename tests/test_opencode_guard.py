"""Exercise the installed bare command via cmd.exe or the POSIX shell."""
from __future__ import annotations

import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from setup_lib import Reporter
from setup_managed_tools import reconcile_builtin_tool
from setup_manifest import empty_manifest
from setup_tools import parse_tool_specs
from proxy_tools import _guarded_args
from setup_inventory import (command_paths, executable_inventory, guarded_opencode_origin,
                             guarded_opencode_target, npm_opencode_version, raw_opencode_target)


class SocksProbe(socketserver.BaseRequestHandler):
    def handle(self):
        if self.request.recv(3) == b"\x05\x01\x00":
            self.request.sendall(b"\x05\x00")


class OpencodeGuardTests(unittest.TestCase):
    def test_relocated_native_requires_release_hash_before_either_version_probe(self):
        import hashlib
        import opencode_legacy
        import proxy_tools

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home, volume = root / "home", root / "volume"
            home.mkdir()
            (volume / "bin").mkdir(parents=True)
            link = home / ".opencode"
            if os.name == "nt":
                subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(volume)],
                               check=True, capture_output=True)
            else:
                link.symlink_to(volume, target_is_directory=True)
            target = volume / "bin" / ("opencode.exe" if os.name == "nt" else "opencode")
            target.write_bytes(b"unregistered native fixture")
            target.chmod(0o755)
            with patch.object(Path, "home", return_value=home), \
                 patch.dict(os.environ, {"PATH": str(link / "bin")}), \
                 patch("proxy_tools.run", side_effect=AssertionError("unexpected version probe")), \
                 patch("proxy_tools.subprocess.Popen", side_effect=AssertionError("unexpected launch")):
                self.assertEqual(raw_opencode_target()[0], target)
                for guarded in (True, False):
                    self.assertEqual(proxy_tools._launch_with_proxy("opencode", ["--version"], {}, guarded, None), 78)
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                with patch.dict(opencode_legacy._NATIVE_RELEASES, {digest: "2.4.6"}):
                    self.assertEqual(guarded_opencode_target(), (target, [str(target)]))
                if os.name != "nt":
                    other = volume / "another-file"
                    target.rename(other)
                    target.symlink_to(other)
                    self.assertEqual(proxy_tools._launch_with_proxy("opencode", [], {}, False, None), 78)

    def test_verified_npm_v1_is_metadata_only_and_explicit_launch_preserves_v1_args(self):
        from unittest import mock
        import proxy_tools
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            package = root / "npm/node_modules/opencode-ai"
            target = package / "bin/opencode"
            target.parent.mkdir(parents=True)
            target.write_text("#!/usr/bin/env node\nprocess.exit(99)\n")
            target.chmod(0o755)
            (package / "package.json").write_text(json.dumps({
                "name": "opencode-ai", "version": "1.18.34", "bin": {"opencode": "bin/opencode"},
            }))
            candidate, argv = target, [str(target)]
            dirs = str(root / "npm")
            if os.name == "nt":
                node = Path(shutil.which("node.exe")).resolve()
                candidate = root / "npm/opencode.cmd"
                candidate.write_text('@node "%~dp0node_modules\\opencode-ai\\bin\\opencode" %*\n')
                argv = [str(node), str(target)]
                dirs += os.pathsep + str(node.parent)
            else:
                (root / "npm/opencode").symlink_to(target)
            with patch.dict(os.environ, {"PATH": dirs}), \
                 mock.patch("setup_inventory.run", side_effect=AssertionError("metadata executed")):
                self.assertEqual(raw_opencode_target(), (candidate, argv))
                self.assertEqual(executable_inventory("opencode")[0].version, "1.18.34")
                with self.assertRaisesRegex(ValueError, "V2"):
                    guarded_opencode_target()
            child = mock.Mock()
            child.wait.return_value = 37
            with patch.dict(os.environ, {"PATH": dirs}), \
                 mock.patch("proxy_tools.run", return_value=mock.Mock(returncode=0, stdout="1.18.34", stderr="")), \
                 mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
                 mock.patch("proxy_tools._show_routerai_status"), \
                 mock.patch("proxy_tools.subprocess.Popen", return_value=child) as popen:
                self.assertEqual(proxy_tools._launch_with_proxy("opencode", ["run", "hello"], {}, False, None), 37)
            self.assertEqual(popen.call_args.args[0], [*argv, "run", "hello"])

    @unittest.skipIf(os.name == "nt", "POSIX npm symlink fixture")
    def test_system_npm_v2_is_read_only_but_damaged_managed_record_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / "node_modules/@opencode/cli"
            target = package / "bin/opencode"
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\nexit 99\n")
            target.chmod(0o755)
            (package / "package.json").write_text(json.dumps({
                "name": "@opencode/cli", "version": "2.4.2", "bin": {"opencode": "bin/opencode"},
            }))
            (root / "opencode").symlink_to(target)
            with patch.dict(os.environ, {"PATH": str(root)}):
                self.assertEqual(guarded_opencode_target(), (target, [str(target)]))
                self.assertFalse((root / ".agent-toolchain-opencode").exists())
                store = root / ".agent-toolchain-opencode"
                store.mkdir()
                (store / "install.json").write_text("{broken")
                with self.assertRaises(ValueError):
                    guarded_opencode_target()
                with self.assertRaises(ValueError):
                    guarded_opencode_origin(target)
                self.assertEqual((store / "install.json").read_text(), "{broken")

    @unittest.skipIf(os.name == "nt", "POSIX npm symlink fixture")
    def test_cached_origin_survives_absent_path_but_rejects_competing_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / "node_modules/@opencode/cli"
            target = package / "bin/opencode.cjs"
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\nexit 99\n")
            target.chmod(0o755)
            (package / "package.json").write_text(json.dumps({
                "name": "@opencode/cli", "version": "2.4.2", "bin": {"opencode": "bin/opencode.cjs"},
            }))
            other = root / "other"
            other.mkdir()
            (other / "opencode").write_text("#!/bin/sh\nexit 42\n")
            (other / "opencode").chmod(0o755)
            with patch.dict(os.environ, {"PATH": "", "HOME": str(root)}):
                from opencode_legacy import guarded_backend, reconcile_installation
                reconcile_installation(target, check=False)
                backend = guarded_backend(target)
                self.assertEqual(guarded_opencode_origin(target), (target, [str(backend)]))
                from unittest import mock
                import proxy_tools
                child = mock.Mock()
                child.wait.return_value = 37
                with mock.patch("proxy_tools.run", return_value=mock.Mock(
                    returncode=0, stdout="opencode v2.4.2", stderr="",
                )), mock.patch("proxy_tools.load_cache", return_value={"tools": {}}), \
                     mock.patch("proxy_tools._show_routerai_status"), \
                     mock.patch("proxy_tools.subprocess.Popen", return_value=child) as popen:
                    self.assertEqual(proxy_tools._launch_with_proxy(
                        "opencode", ["-s", "ses_cached"], {}, True, None, target,
                    ), 37)
                self.assertEqual(popen.call_args.args[0], [str(backend), "--standalone", "-s", "ses_cached"])
            with patch.dict(os.environ, {"PATH": str(other)}), self.assertRaises(ValueError):
                guarded_opencode_origin(target)
            (root / "opencode").symlink_to(target)
            with patch.dict(os.environ, {"PATH": os.pathsep.join((str(root), str(other)))}):
                self.assertEqual(len(command_paths("opencode")), 2)
                with self.assertRaises(ValueError):
                    guarded_opencode_origin(target)
                with self.assertRaises(ValueError):
                    guarded_opencode_target()

    def test_inventory_never_executes_opencode_even_with_conflicting_npm_shim(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            npm = root / "npm"
            vendor = npm / "node_modules/@opencode/cli"
            backend = vendor / "bin/opencode.cjs"
            backend.parent.mkdir(parents=True)
            backend.write_text("#!/bin/sh\nexit 99\n")
            backend.chmod(0o755)
            (vendor / "package.json").write_text(json.dumps({
                "name": "@opencode/cli", "version": "2.4.2",
                "bin": {"opencode": "bin/opencode.cjs"},
            }))
            self.assertEqual(npm_opencode_version(vendor), "2.4.2")
            other = root / "other"
            other.mkdir()
            foreign = other / ("opencode.exe" if os.name == "nt" else "opencode")
            foreign.write_text("#!/bin/sh\nexit 99\n")
            foreign.chmod(0o755)
            if os.name == "nt":
                (npm / "opencode.cmd").write_text(
                    '@node "%~dp0node_modules\\@opencode\\cli\\bin\\opencode.cjs" %*\n'
                )
            else:
                (npm / "opencode").symlink_to(backend)
            with patch.dict(os.environ, {"PATH": os.pathsep.join((str(npm), str(other)))}), \
                    patch("setup_inventory.run", side_effect=AssertionError("opencode executed")):
                items = executable_inventory("opencode")
            self.assertEqual(len(items), 2)
            self.assertIn("2.4.2", [item.version for item in items])
            self.assertIn(None, [item.version for item in items])
            (vendor / "package.json").write_text(json.dumps({
                "name": "@opencode/cli", "version": "2.4.2",
                "bin": {"opencode": "../foreign"},
            }))
            self.assertIsNone(npm_opencode_version(vendor))

    def test_explicit_server_and_service_are_refused(self):
        for args in (["service", "start"], ["--no-standalone"], ["--standalone", "false"], ["--server=x"], ["run", "--attach", "x"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                _guarded_args(args, "opencode v2.4.2")
        args, _ = _guarded_args(["--prompt", "--standalone"], "opencode v2.4.2")
        self.assertEqual(args, ["--standalone", "--prompt", "--standalone"])

    def test_installed_bare_opencode_never_starts_without_proxy(self):
        with tempfile.TemporaryDirectory(prefix="opencode guard ") as temp:
            root = Path(temp)
            bindir, npm, cwd = root / "managed", root / "npm", root / "project"
            cwd.mkdir()
            package = npm / "node_modules/@opencode/cli"
            target = package / "bin/opencode.cjs"
            target.parent.mkdir(parents=True)
            package.joinpath("package.json").write_text(json.dumps({
                "name": "@opencode/cli", "version": "2.4.2", "bin": {"opencode": "bin/opencode.cjs"},
            }))
            log = root / "starts.jsonl"
            # Every backend entry, including --version, leaves evidence before it does anything else.
            target.write_text(
                "#!/usr/bin/env node\n"
                "const fs = require('node:fs');\n"
                "const args = process.argv.slice(2);\n"
                "fs.appendFileSync(process.env.START_LOG, JSON.stringify({args, cwd: process.cwd(), "
                "proxy: process.env.HTTPS_PROXY}) + '\\n');\n"
                "if (args[0] === '--version') console.log('opencode v2.4.2'); else process.exitCode = 37;\n"
            )
            if os.name == "nt":
                (npm / "opencode.ps1").write_text('node "$PSScriptRoot/node_modules/@opencode/cli/bin/opencode.cjs" @args\n')
                (npm / "opencode.cmd").write_text('@node "%~dp0node_modules\\@opencode\\cli\\bin\\opencode.cjs" %*\n')
            else:
                target.chmod(0o755)
                (npm / "opencode").symlink_to(target)
            cache = root / "status.json"
            cache.write_text(json.dumps({"schema": 1, "fetched_at": time.time(),
                                         "status": {"schema": 1, "_managed_notice": "test"}}))
            node = Path(shutil.which("node") or self.fail("node is required")).resolve()
            system_dirs = [str(Path(sys.executable).parent), str(node.parent), os.defpath]
            if os.name == "nt":
                system_dirs.append(str(Path(os.environ["SystemRoot"]) / "System32"))
            env = {"HOME": str(root), "USERPROFILE": str(root),
                   "PATH": os.pathsep.join([str(bindir), str(npm), *system_dirs]),
                   "AGENT_TOOLCHAIN_BIN_DIR": str(bindir), "AGENT_TOOLCHAIN_DATA_DIR": str(root / "data"),
                   "AGENT_TOOLCHAIN_ROUTERAI_STATUS_CACHE": str(cache),
                   "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1", "START_LOG": str(log),
                   "PYTHONIOENCODING": "utf-8"}
            with patch.dict(os.environ, env):
                config = json.loads((ROOT / "config_data.json").read_text(encoding="utf-8"))
                specs, error = parse_tool_specs(config["managed_environment"])
                self.assertIsNone(error)
                spec = specs["proxy-tools"]
                manifest, report = empty_manifest(), Reporter()
                self.assertTrue(reconcile_builtin_tool(spec, report, check=False, manifest=manifest))
                self.assertFalse(report.has_conflict, report.results)
                self.assertFalse(reconcile_builtin_tool(spec, Reporter(), check=False, manifest=manifest))
                self.assertFalse(log.exists())
                shadowed = os.pathsep.join([str(npm), str(bindir), *system_dirs])
                with patch.dict(os.environ, {"PATH": shadowed}):
                    blocked = Reporter()
                    before = json.dumps(manifest, sort_keys=True)
                    self.assertFalse(reconcile_builtin_tool(spec, blocked, check=True, manifest=manifest))
                    self.assertFalse(blocked.has_conflict, blocked.results)
                    self.assertEqual(os.environ["PATH"], shadowed)
                    self.assertEqual(json.dumps(manifest, sort_keys=True), before)
                    self.assertFalse(log.exists())

                def invoke(args):
                    shell = ([os.environ["COMSPEC"], "/d", "/c", "opencode", *args] if os.name == "nt"
                             else ["/bin/sh", "-c", 'exec opencode "$@"', "sh", *args])
                    return subprocess.run(shell, cwd=cwd, capture_output=True, timeout=15)

                with socket.socket() as closed:
                    closed.bind(("127.0.0.1", 0))
                    os.environ["AGENT_TOOLCHAIN_SOCKS_PORT"] = str(closed.getsockname()[1])
                    with patch.dict(os.environ, {"PATH": shadowed}):
                        old = invoke(["--version"])
                        self.assertEqual(old.returncode, 78, old.stderr)
                        self.assertFalse(log.exists())
                    for args in ([], ["-s", "ses_guard"], ["--version"], ["run", "hello world"]):
                        cp = invoke(args)
                        self.assertEqual(cp.returncode, 78, cp.stderr)
                        self.assertIn(b"SOCKS5", cp.stderr)
                        self.assertFalse(log.exists(), args)

                    if os.name == "nt":
                        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
                        cp = subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command",
                                             "opencode -s ses_guard; exit $LASTEXITCODE"],
                                            env={**os.environ, "PATH": shadowed}, cwd=cwd,
                                            capture_output=True, timeout=20)
                        self.assertEqual(cp.returncode, 78, cp.stderr)
                        self.assertIn(b"SOCKS5", cp.stderr)
                        self.assertFalse(log.exists())

                with socketserver.TCPServer(("127.0.0.1", 0), SocksProbe) as server:
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        os.environ["AGENT_TOOLCHAIN_SOCKS_PORT"] = str(server.server_address[1])
                        args = ["-s", "ses_guard", "--prompt", "two words"]
                        cp = invoke(args)
                        self.assertEqual(cp.returncode, 37, cp.stderr)
                        starts = [json.loads(line) for line in log.read_text().splitlines()]
                        self.assertEqual([x["args"] for x in starts], [["--version"], ["--standalone", *args]])
                        self.assertEqual(starts[0]["proxy"], starts[1]["proxy"])
                        self.assertTrue(starts[1]["proxy"].startswith("http://127.0.0.1:"))
                        self.assertEqual(Path(starts[1]["cwd"]), cwd)
                        explicit = bindir / ("opencode-proxied.cmd" if os.name == "nt" else "opencode-proxied")
                        proxied = subprocess.run([str(explicit), *args], cwd=cwd, capture_output=True, timeout=15)
                        self.assertEqual(proxied.returncode, 37, proxied.stderr)
                        starts = [json.loads(line) for line in log.read_text().splitlines()]
                        self.assertEqual([x["args"] for x in starts[-2:]], [["--version"], ["--standalone", *args]])
                        self.assertEqual(starts[-1]["proxy"], starts[-2]["proxy"])
                        debug = subprocess.run([str(explicit), "debug", "--help"], cwd=cwd,
                                               capture_output=True, timeout=15)
                        self.assertEqual(debug.returncode, 37, debug.stderr)
                        self.assertEqual(debug.stderr.count(b"opencode-proxied 0."), 1)
                        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["args"], ["debug", "--help"])
                        with patch.dict(os.environ, {"PATH": shadowed}):
                            self.assertEqual(invoke(args).returncode, 37)
                        extra = root / "foreign"
                        extra.mkdir()
                        shutil.copy2(npm / ("opencode.cmd" if os.name == "nt" else "opencode"),
                                     extra / ("opencode.cmd" if os.name == "nt" else "opencode"))
                        with patch.dict(os.environ, {"PATH": os.environ["PATH"] + os.pathsep + str(extra)}):
                            self.assertEqual(invoke(args).returncode, 78)
                            self.assertEqual(len(log.read_text().splitlines()), 8)
                            before = log.read_text()
                            denied = subprocess.run([str(explicit), *args], cwd=cwd, capture_output=True, timeout=15)
                            self.assertEqual(denied.returncode, 78, denied.stderr)
                            self.assertEqual(log.read_text(), before)
                    finally:
                        server.shutdown()
                        thread.join()

                public = bindir / ("opencode.cmd" if os.name == "nt" else "opencode")
                public.unlink()
                public.write_bytes(b"foreign command")
                if os.name != "nt":
                    public.chmod(0o755)
                conflict = Reporter()
                reconcile_builtin_tool(spec, conflict, check=False, manifest=manifest)
                self.assertTrue(conflict.has_conflict)
                self.assertEqual(public.read_bytes(), b"foreign command")
                self.assertNotIn("opencode", manifest["managed_tools"]["proxy-tools"]["entrypoints"])


if __name__ == "__main__":
    unittest.main()
