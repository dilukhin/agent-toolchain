"""Disposable cross-platform npm registry: real install, optional dependency and shims."""
from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import opencode_legacy
import setup_inventory
import setup_opencode_npm_fresh as npm_fresh
import setup_runtime
from setup_lib import Reporter, STATE_CONFIGURED, STATE_CONFLICT, STATE_FAILED, STATE_INFO, STATE_MISSING, STATE_OK

VERSION = "2.4.1"
PLACEHOLDER = (
    b'echo "Error: @opencode/cli\'s postinstall script was not run." >&2\n'
    b'echo "" >&2\n'
    b'echo "This occurs when installation scripts are disabled." >&2\n'
    b'echo "Run the package postinstall script or reinstall with scripts enabled." >&2\n'
    b'exit 1\n'
)


def _archive(destination: Path, metadata: dict, files: dict[str, bytes]) -> None:
    with tarfile.open(destination, "w:gz") as archive:
        for name, content in {"package/package.json": json.dumps(metadata).encode(),
                              **{"package/" + name: payload for name, payload in files.items()}}.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755 if name.startswith("package/bin/") else 0o644
            archive.addfile(info, io.BytesIO(content))


class NpmFreshE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.npm, self.node = shutil.which("npm"), shutil.which("node")
        self.assertIsNotNone(self.npm, "integration requires real npm")
        self.assertIsNotNone(self.node, "integration requires real node")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.prefix = self.home / "npm"
        self.prefix.mkdir(mode=0o700)
        self.bin = self.prefix if os.name == "nt" else self.prefix / "bin"
        if os.name != "nt":
            self.bin.mkdir(mode=0o700)
        self.command = self.bin / ("opencode.cmd" if os.name == "nt" else "opencode")
        system = {"Windows": "windows", "Linux": "linux", "Darwin": "darwin"}.get(platform.system())
        arch = {"x86_64": "x64", "AMD64": "x64", "arm64": "arm64",
                "aarch64": "arm64"}.get(platform.machine())
        self.assertIsNotNone(system, "integration needs supported OS")
        self.assertIsNotNone(arch, "integration needs supported CPU")
        self.optional_name = f"@opencode/cli-{system}-{arch}"
        # A non-runnable native header is enough: a successful guard must never execute it.
        self.native = (b"MZ" + b"\0" * 126 if os.name == "nt" else
                       b"\x7fELF" + b"\0" * 126 if system == "linux" else
                       b"\xcf\xfa\xed\xfe" + b"\0" * 126)
        self.log = self.root / "postinstall.log"
        self.main_tarball = self.root / "cli.tgz"
        self.optional_tarball = self.root / "optional.tgz"
        _archive(self.main_tarball, {
            "name": "@opencode/cli", "version": VERSION,
            "bin": {"opencode": "./bin/opencode.exe", "opencode2": "./bin/opencode.exe"},
            "scripts": {"postinstall": "node ./postinstall.mjs"},
            "optionalDependencies": {self.optional_name: VERSION},
        }, {
            "bin/opencode.exe": PLACEHOLDER,
            "postinstall.mjs": (
                "import fs from 'node:fs';\n"
                "import { spawnSync } from 'node:child_process';\n"
                "import path from 'node:path';\n"
                "import { fileURLToPath } from 'node:url';\n"
                "fs.appendFileSync(process.env.VENDOR_LAUNCH_LOG, '--version\\n');\n"
                "spawnSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "
                "'bin/opencode.exe'), ['--version']);\n"
            ).encode(),
        })
        _archive(self.optional_tarball, {
            "name": self.optional_name, "version": VERSION,
            "os": [platform.system().lower().replace("windows", "win32")],
            "cpu": [arch],
        }, {"bin/" + ("opencode.exe" if os.name == "nt" else "opencode"): self.native})

        archives = {"/tar/cli.tgz": self.main_tarball.read_bytes(),
                     "/tar/optional.tgz": self.optional_tarball.read_bytes()}
        second = "2.4.2"
        # npm replaces the whole package tree. Exercise a genuine second
        # install, not an edit that leaves all our adjacent files intact.
        for filename, original in (("cli", self.main_tarball), ("optional", self.optional_tarball)):
            with tarfile.open(original, "r:gz") as tgz:
                data = json.load(tgz.extractfile("package/package.json"))
                entries = {m.name.removeprefix("package/"): tgz.extractfile(m).read()
                           for m in tgz if m.isfile() and m.name != "package/package.json"}
            data["version"] = second
            if filename == "cli":
                data["optionalDependencies"] = {self.optional_name: second}
            else:
                for entry in entries:
                    entries[entry] += b"updated"
            archive = self.root / f"{filename}-{second}.tgz"
            _archive(archive, data, entries)
            archives["/tar/" + archive.name] = archive.read_bytes()
        self.optional_available = True
        self.latest = VERSION
        owner = self

        class Registry(BaseHTTPRequestHandler):
            def do_GET(self):
                requested = unquote(self.path).split("?", 1)[0].lower()
                if not owner.optional_available and (requested == "/" + owner.optional_name or
                                                     requested == "/tar/optional.tgz"):
                    self.send_error(404)
                    return
                if requested in archives:
                    payload, content_type = archives[requested], "application/octet-stream"
                elif requested in ("/@opencode/cli", "/@opencode/plugin", "/" + owner.optional_name):
                    name = requested[1:]
                    filename = "cli.tgz" if name == "@opencode/cli" else "optional.tgz"
                    def dist(tarball):
                        url = "/tar/" + tarball
                        sri = base64.b64encode(hashlib.sha512(archives[url]).digest()).decode("ascii")
                        return {"tarball": owner.registry + url, "integrity": "sha512-" + sri}

                    metadata = {
                        "name": name, "version": VERSION,
                        "dist": dist(filename),
                    }
                    if name == "@opencode/cli":
                        metadata.update({
                            "bin": {"opencode": "bin/opencode.exe", "opencode2": "bin/opencode.exe"},
                            "scripts": {"postinstall": "node ./postinstall.mjs"},
                            "optionalDependencies": {owner.optional_name: VERSION},
                        })
                    updated = {**metadata, "version": second,
                               "dist": dist(filename.replace(".tgz", "-2.4.2.tgz"))}
                    if name == "@opencode/cli":
                        updated["optionalDependencies"] = {owner.optional_name: second}
                    payload = json.dumps({
                        "name": name, "dist-tags": {"latest": owner.latest},
                        "versions": {VERSION: metadata, second: updated},
                    }).encode()
                    content_type = "application/json"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _format, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Registry)
        self.registry = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env = {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "PATH": os.pathsep.join((str(self.bin), str(Path(self.node).parent),
                                     str(Path(self.npm).parent),
                                     str(Path(os.environ["SystemRoot"]) / "System32")
                                     if os.name == "nt" else os.defpath)),
            "npm_config_prefix": str(self.prefix),
            "npm_config_registry": self.registry,
            "npm_config_cache": str(self.root / "npm-cache"),
            "npm_config_userconfig": str(self.root / "empty-user.npmrc"),
            "npm_config_globalconfig": str(self.root / "empty-global.npmrc"),
            "npm_config_ignore_scripts": "false",
            "npm_config_audit": "false", "npm_config_fund": "false",
            "npm_config_update_notifier": "false",
            "VENDOR_LAUNCH_LOG": str(self.log),
            "AGENT_TOOLCHAIN_BIN_DIR": str(self.root / "public"),
            "AGENT_TOOLCHAIN_DATA_DIR": str(self.root / "toolchain-data"),
            "AGENT_TOOLCHAIN_STATE_DIR": str(self.root / "toolchain-state"),
        }
        if os.name == "nt":
            self.env.update({key: os.environ[key] for key in
                             ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT", "TEMP", "TMP")
                             if key in os.environ})
        (self.root / "empty-user.npmrc").write_text("")
        (self.root / "empty-global.npmrc").write_text("")
        environment = patch.dict(os.environ, self.env)
        environment.start()
        self.addCleanup(environment.stop)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def _apply(self, *, check: bool = False) -> Reporter:
        reporter = Reporter()
        setup_runtime._reconcile_opencode_cli(
            {"dependencies": {"opencode-cli-package": "@opencode/cli"}},
            reporter, check=check, npm=self.npm,
        )
        return reporter

    def _vendor(self) -> Path:
        layout = npm_fresh.locate(self.npm)
        self.assertEqual(layout.command, self.command)
        return layout.vendor

    def test_postinstall_active_without_ignore_scripts(self) -> None:
        probe = self.root / "probe"
        result = subprocess.run(
            [self.npm, "install", "-g", "--prefix", str(probe), "@opencode/cli@" + VERSION],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), ["--version"])
        optional = (probe / "node_modules/@opencode/cli/node_modules" if os.name == "nt" else
                    probe / "lib/node_modules/@opencode/cli/node_modules") / self.optional_name
        self.assertTrue((optional / "package.json").is_file())

    def test_platform_source_for_explicit_adopt_uses_installed_optional_package(self) -> None:
        layout = npm_fresh.locate(self.npm)
        package, command = layout.package, layout.command
        result = subprocess.run(
            [self.npm, "install", "-g", "--prefix", str(self.prefix), "--ignore-scripts",
             "--bin-links=false", "@opencode/cli@" + VERSION],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(command.exists())
        vendor, source, digest = npm_fresh.platform_source(package, VERSION)
        self.assertEqual(vendor, package / "bin/opencode.exe")
        self.assertEqual(source.name, "opencode.exe" if os.name == "nt" else "opencode")
        self.assertEqual(source.read_bytes(), self.native)
        self.assertEqual(digest, hashlib.sha256(vendor.read_bytes()).hexdigest())
        self.assertEqual(vendor.read_bytes(), PLACEHOLDER)
        self.assertFalse(self.log.exists())

    def test_outside_home_refused_before_install(self) -> None:
        outside = self.root / "outside"
        with patch.dict(os.environ, {"npm_config_prefix": str(outside)}):
            reporter = self._apply()
        self.assertEqual(reporter.results[-1].state, STATE_CONFLICT, reporter.results)
        self.assertIn("вне домашнего", reporter.results[-1].detail)
        self.assertFalse((outside / "node_modules/@opencode/cli").exists())
        self.assertFalse((outside / "lib/node_modules/@opencode/cli").exists())
        self.assertFalse(self.log.exists())

    def test_off_path_prefix_install_is_guarded_before_shims(self) -> None:
        vendor = self._vendor()
        path = self.env["PATH"].split(os.pathsep)
        with patch.dict(os.environ, {"PATH": os.pathsep.join(path[1:])}):
            self.assertEqual(setup_inventory.command_paths("opencode"), [])
            reporter = self._apply()
            receipt = npm_fresh.Layout(self.prefix).store / "install.json"
            timestamp = receipt.stat().st_mtime_ns
            for check in (True, False):
                result = self._apply(check=check)
                self.assertEqual(result.results[-1].state, STATE_OK, result.results)
                self.assertTrue(any(row.component == "OpenCode PATH" and row.state == STATE_INFO
                                    for row in result.results))
                self.assertEqual(receipt.stat().st_mtime_ns, timestamp)
        self.assertEqual(reporter.results[-1].state, STATE_CONFIGURED,
                         (reporter.results, [str(p.relative_to(self.prefix)) for p in self.prefix.rglob("*")]))
        self.assertTrue(self.command.exists())
        self.assertNotEqual(opencode_legacy.guarded_backend(vendor), vendor)
        self.assertFalse(self.log.exists(), "npm postinstall or raw vendor was executed")
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            env = {**self.env, "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                   "AGENT_TOOLCHAIN_SOCKS_PORT": str(closed.getsockname()[1])}
            result = subprocess.run(
                ["cmd", "/d", "/c", "opencode", "--version"] if os.name == "nt" else
                ["opencode", "--version"], env=env, cwd=self.root,
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertFalse(self.log.exists())

    def test_missing_optional_recovers_pinned_version_after_registry_restored(self) -> None:
        self.optional_available = False
        reporter = self._apply()
        self.assertEqual(reporter.results[-1].state, STATE_FAILED, reporter.results)
        self.assertIn("optionalDependency", reporter.results[-1].detail)
        self.assertFalse(self.command.exists())
        self.assertFalse(self.log.exists())
        layout = npm_fresh.Layout(self.prefix)
        before = layout.intent.read_bytes()
        self.assertEqual(json.loads(before)["version"], VERSION)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        self.optional_available, self.latest = True, "2.4.2"
        self.assertEqual(self._apply(check=True).results[-1].state, STATE_MISSING)
        self.assertFalse(self.command.exists())
        self.assertEqual(before, layout.intent.read_bytes())
        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(npm_fresh.reconcile_recorded(layout, check=True), (VERSION, False))
        self.assertEqual(opencode_legacy.guarded_backend(layout.vendor).read_bytes(), self.native)
        self.assertFalse(layout.intent.exists())
        self.assertFalse(self.log.exists())

    def test_untracked_scriptless_global_package_is_not_resumed(self):
        layout = npm_fresh.Layout(self.prefix)
        subprocess.run([self.npm, "install", "-g", "--prefix", str(self.prefix), "--ignore-scripts",
                        "--bin-links=false", "@opencode/cli@" + VERSION], check=True, env=self.env, cwd=self.root, timeout=60)
        result = self._apply()
        self.assertEqual(result.results[-1].state, STATE_CONFLICT, result.results)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        self.assertFalse(self.command.exists())
        self.assertFalse(layout.store.exists())

    def test_install_intent_is_bound_to_physical_prefix(self):
        layout = npm_fresh.Layout(self.prefix)
        self.optional_available = False
        self.assertEqual(self._apply().results[-1].state, STATE_FAILED)
        other = npm_fresh.Layout(self.home / "other-npm")
        other.prefix.mkdir(mode=0o700)
        other.store.mkdir(parents=True, mode=0o700)
        shutil.copyfile(layout.intent, other.intent)
        self.optional_available = True
        with patch.dict(os.environ, {"npm_config_prefix": str(other.prefix)}):
            for check in (True, False):
                result = self._apply(check=check)
                self.assertEqual(result.results[-1].state, STATE_CONFLICT, result.results)
                self.assertIn("не соответствует npm prefix", result.results[-1].detail)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        self.assertFalse(other.package.exists())
        self.assertFalse(self.log.exists())

    def test_guard_published_but_shims_interrupted(self):
        layout = npm_fresh.Layout(self.prefix)
        with patch.object(npm_fresh, "_publish_shims", side_effect=InterruptedError("stop before shims")):
            result = self._apply()
        self.assertEqual(result.results[-1].state, STATE_FAILED, result.results)
        self.assertFalse(self.command.exists())
        backend = opencode_legacy.guarded_backend(layout.vendor)
        stamp = backend.stat().st_mtime_ns
        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(backend.stat().st_mtime_ns, stamp)
        self.assertFalse(layout.intent.exists())
        self.assertFalse(self.log.exists())

    def test_partial_main_package_fills_only_missing_release_files(self):
        layout = npm_fresh.Layout(self.prefix)
        self.optional_available = False
        self.assertEqual(self._apply().results[-1].state, STATE_FAILED)
        # Snapshot of an interrupted extraction: manifest exists, declared bin doesn't.
        layout.vendor.rename(self.root / "absent-bin")
        manifest = layout.package / "package.json"
        stamp = manifest.stat().st_mtime_ns
        self.optional_available = True
        foreign = layout.vendor.parent / ".agent-toolchain-stage-foreign"
        foreign.mkdir()
        (foreign / "original").write_text("user file")
        refused = self._apply()
        self.assertTrue(refused.has_conflict, refused.results)
        self.assertEqual((foreign / "original").read_text(), "user file")
        self.assertFalse(layout.vendor.exists())
        self.assertFalse(layout.command.exists())
        foreign.rename(self.root / foreign.name)
        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(manifest.stat().st_mtime_ns, stamp)
        self.assertEqual(npm_fresh.reconcile_recorded(layout, check=True), (VERSION, False))
        self.assertFalse(self.log.exists())

    def _stop_after_unpack(self):
        layout = npm_fresh.Layout(self.prefix)
        with patch.object(opencode_legacy, "reconcile_installation", side_effect=InterruptedError("stop after unpack")):
            self.assertEqual(self._apply().results[-1].state, STATE_FAILED)
        self.assertTrue(layout.intent.is_file())
        self.assertFalse(layout.receipt.exists())
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        _, payload, _ = npm_fresh.platform_source(layout.package, VERSION)
        self.assertEqual(payload.read_bytes(), self.native)
        self.latest = "2.4.2"  # the reference must still be VERSION
        return layout, payload

    def _assert_unpublished(self, layout):
        self.assertTrue(layout.intent.is_file())
        self.assertFalse(layout.receipt.exists())
        self.assertFalse(any(layout.store.glob("sha256-*")))
        self.assertFalse(any(os.path.lexists(shim) for shim in npm_fresh._slots(self.prefix)))
        self.assertFalse(self.log.exists())

    def test_apply_recovers_after_process_exit_before_first_guard_record(self):
        layout = npm_fresh.Layout(self.prefix)
        code = """
import os, sys
import opencode_legacy
from setup_runtime import _reconcile_opencode_cli
from setup_lib import Reporter

def crash_before_record(path, directory, previous, data):
    assert previous is None
    assert (directory / "launcher").is_file() and (directory / "original").is_file()
    os._exit(51)

opencode_legacy._write_record = crash_before_record
report = Reporter()
_reconcile_opencode_cli({"dependencies": {"opencode-cli-package": "@opencode/cli"}}, report, False, sys.argv[1])
report.render()
"""
        child = subprocess.run([sys.executable, "-B", "-c", code, self.npm], cwd=ROOT, env=self.env,
                               capture_output=True, timeout=90)
        self.assertEqual(child.returncode, 51, child.stdout + child.stderr)
        self._assert_unpublished(layout)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)

        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(opencode_legacy.guarded_backend(layout.vendor).read_bytes(), self.native)
        self.assertFalse(layout.intent.exists())
        self.assertEqual(npm_fresh.reconcile_recorded(layout, check=True), (VERSION, False))
        receipt = layout.receipt.stat().st_mtime_ns
        repeated = self._apply()
        self.assertEqual(repeated.results[-1].state, STATE_OK, repeated.results)
        self.assertEqual(layout.receipt.stat().st_mtime_ns, receipt)
        self.assertFalse(self.log.exists())

    def test_npm_guard_refuses_separate_volume_before_first_record(self):
        layout, _ = self._stop_after_unpack()
        real_stat = Path.stat

        def split_volume(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path != layout.store or not kwargs.get("follow_symlinks", True):
                return info
            fields = list(info)
            fields[stat.ST_DEV] = info.st_dev + 1
            return os.stat_result(fields)

        with patch.object(Path, "stat", split_volume):
            refused = self._apply()
        self.assertTrue(refused.has_conflict, refused.results)
        self.assertIn("на одном томе", refused.results[-1].detail)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        self._assert_unpublished(layout)

    def test_retry_after_unpack_preserves_edited_placeholder(self):
        layout, _ = self._stop_after_unpack()
        edited = PLACEHOLDER.replace(b"exit 1", b"# user's note\nexit 1")
        layout.vendor.write_bytes(edited)
        report = self._apply()
        self.assertTrue(report.has_conflict, report.results)
        self.assertIn(str(layout.vendor), report.results[-1].detail)
        self.assertEqual(layout.vendor.read_bytes(), edited)
        self._assert_unpublished(layout)

    def test_retry_after_unpack_rejects_edited_platform_file(self):
        layout, payload = self._stop_after_unpack()
        edited = self.native[:-1] + b"!"  # valid header and same size
        payload.write_bytes(edited)
        # A shim discovered by the managed phase cannot make the first receipt either.
        with self.assertRaisesRegex(ValueError, "первая установка"):
            opencode_legacy.reconcile_installation(layout.vendor, check=False)
        report = self._apply()
        self.assertTrue(report.has_conflict, report.results)
        self.assertIn(str(payload), report.results[-1].detail)
        self.assertEqual(payload.read_bytes(), edited)
        self.assertEqual(layout.vendor.read_bytes(), PLACEHOLDER)
        self._assert_unpublished(layout)

    def test_retry_after_unpack_restores_missing_script_without_running_it(self):
        layout, _ = self._stop_after_unpack()
        script = layout.package / "postinstall.mjs"
        script.rename(self.root / "original.mjs")
        report = self._apply()
        self.assertEqual(report.results[-1].state, STATE_CONFIGURED, report.results)
        self.assertTrue(script.is_file(), "missing release file was not restored")
        self.assertEqual(script.read_bytes(), (self.root / "original.mjs").read_bytes())
        self.assertEqual(npm_fresh.reconcile_recorded(layout, check=True), (VERSION, False))
        self.assertEqual(opencode_legacy.guarded_backend(layout.vendor).read_bytes(), self.native)
        self.assertFalse(layout.intent.exists())
        self.assertFalse(self.log.exists())

    def test_retry_uses_reference_sha_if_payload_changes_before_receipt(self):
        layout, payload = self._stop_after_unpack()
        payload.rename(self.root / "absent-payload")
        verify = npm_fresh._verify_and_restore_unrecorded
        edited = self.native[:-1] + b"!"

        def change_after_comparison(*args):
            proof = verify(*args)
            self.assertEqual(payload.read_bytes(), self.native)
            payload.write_bytes(edited)
            return proof

        with patch.object(npm_fresh, "_verify_and_restore_unrecorded", side_effect=change_after_comparison):
            report = self._apply()
        self.assertTrue(report.has_conflict, report.results)
        self.assertIn(str(payload), report.results[-1].detail)
        self.assertEqual(payload.read_bytes(), edited)
        self._assert_unpublished(layout)

    def test_retry_verifies_hoisted_platform_package_without_writing_it(self):
        layout, payload = self._stop_after_unpack()
        dep = payload.parent.parent
        shared = layout.package.parent / dep.name
        dep.rename(shared)
        layout.package.rename(self.root / "previous-unpack")
        source = shared / "bin" / payload.name
        saved = self.root / payload.name
        source.rename(saved)
        refused = self._apply()
        self.assertTrue(refused.has_conflict, refused.results)
        self.assertFalse(source.exists())
        self.assertFalse(layout.package.exists(), "must not run npm install over the live prefix on retry")
        self._assert_unpublished(layout)
        saved.rename(source)
        stamp = source.stat().st_mtime_ns
        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(source.stat().st_mtime_ns, stamp)
        self.assertFalse(dep.exists())
        self.assertEqual(opencode_legacy.guarded_backend(layout.vendor).read_bytes(), self.native)
        self.latest = VERSION
        checked = self._apply(check=True)
        self.assertEqual(checked.results[-1].state, STATE_OK, checked.results)

    def test_pending_guard_receipt_preserves_later_placeholder_edit(self):
        layout = npm_fresh.Layout(self.prefix)
        with patch.object(opencode_legacy, "_publish", side_effect=InterruptedError("stop after checkpoint")):
            self.assertEqual(self._apply().results[-1].state, STATE_FAILED)
        receipt = layout.receipt.read_bytes()
        edited = PLACEHOLDER.replace(b"exit 1", b"# user's note\nexit 1")
        layout.vendor.write_bytes(edited)
        report = self._apply()
        self.assertTrue(report.has_conflict, report.results)
        self.assertEqual(layout.vendor.read_bytes(), edited)
        self.assertEqual(layout.receipt.read_bytes(), receipt)
        self.assertFalse(self.command.exists())
        self.assertFalse(self.log.exists())

    def test_visible_primary_shim_does_not_hide_unfinished_publication(self):
        layout = npm_fresh.Layout(self.prefix)
        publish = npm_fresh._publish_shims
        def partial(*args):
            publish(*args)
            (self.bin / ("opencode2.cmd" if os.name == "nt" else "opencode2")).unlink()
            raise InterruptedError("interrupted publication")
        with patch.object(npm_fresh, "_publish_shims", side_effect=partial):
            self.assertEqual(self._apply().results[-1].state, STATE_FAILED)
        self.assertTrue(layout.command.exists())
        stamp = layout.command.lstat().st_mtime_ns
        resumed = self._apply()
        self.assertEqual(resumed.results[-1].state, STATE_CONFIGURED, resumed.results)
        self.assertEqual(layout.command.lstat().st_mtime_ns, stamp)
        self.assertEqual(npm_fresh.reconcile_recorded(layout, check=True), (VERSION, False))
        self.assertFalse(layout.intent.exists())

    def test_external_npm_reinstall_accepts_platform_sha_not_stub(self):
        vendor = self._vendor()
        self.assertEqual(self._apply().results[-1].state, STATE_CONFIGURED)
        subprocess.run([self.npm, "install", "-g", "--prefix", str(self.prefix), "--ignore-scripts",
                        "@opencode/cli@2.4.2"], check=True, env=self.env, cwd=self.root, timeout=60)
        self.assertEqual(vendor.read_bytes(), PLACEHOLDER)
        sha = hashlib.sha256(self.native + b"updated").hexdigest()
        for check in (True, False):
            with self.assertRaisesRegex(ValueError, sha):
                opencode_legacy.reconcile_installation(vendor, check=check)
        with self.assertRaises(ValueError):
            opencode_legacy.reconcile_installation(vendor, check=False, expected_sha=hashlib.sha256(PLACEHOLDER).hexdigest())
        self.assertTrue(opencode_legacy.reconcile_installation(vendor, check=False, expected_sha=sha))
        self.assertEqual(opencode_legacy.guarded_backend(vendor).read_bytes(), self.native + b"updated")
        self.assertFalse(self.log.exists())

    def test_foreign_shim_refused_before_install(self) -> None:
        self.command.write_bytes(b"foreign shim")
        reporter = self._apply()
        self.assertEqual(reporter.results[-1].state, STATE_CONFLICT, reporter.results)
        self.assertEqual(self.command.read_bytes(), b"foreign shim")
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
