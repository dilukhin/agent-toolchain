import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import shutil
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import opencode_legacy as legacy


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        home = patch.object(Path, "home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.path = self.root / "opencode.cjs"
        self.path.write_bytes(b"process.exit(41)\n")
        self.path.chmod(0o755)

    def test_interpreter_move_reissues_only_known_wrapper(self):
        legacy.reconcile(self.path, check=False)
        backup = legacy.guarded_backend(self.path)
        original = backup.read_bytes()
        old_wrapper = self.path.read_bytes()
        with patch.object(sys, "executable", str(self.root / "different python")):
            with self.assertRaisesRegex(ValueError, "apply"):
                legacy.reconcile(self.path, check=True)
            self.assertEqual(self.path.read_bytes(), old_wrapper)
            self.assertTrue(legacy.reconcile(self.path, check=False))
            self.assertFalse(legacy.reconcile(self.path, check=False))
        self.assertNotEqual(self.path.read_bytes(), old_wrapper)
        self.assertEqual(legacy.guarded_backend(self.path), backup)
        self.assertEqual(backup.read_bytes(), original)

    def test_vendor_wins_between_validation_and_os_replacement(self):
        actual_swap = legacy._capture_replace
        arrived = self.root / "vendor-update"
        arrived.write_bytes(b"version installed concurrently")
        arrived.chmod(0o755)
        def race(stage, path, backup):
            if arrived.exists():
                arrived.replace(path)
            actual_swap(stage, path, backup)
        with patch.object(legacy, "_capture_replace", side_effect=race), self.assertRaisesRegex(ValueError, "adopt"):
            legacy.reconcile(self.path, check=False)
        self.assertEqual(self.path.read_bytes(), b"version installed concurrently")
        with self.assertRaisesRegex(ValueError, "adopt"):
            legacy.reconcile(self.path, check=True)
        legacy.reconcile(self.path, check=False, expected_sha=legacy._digest(self.path))
        self.assertEqual(legacy.guarded_backend(self.path).read_bytes(), b"version installed concurrently")

    def test_interruption_after_exchange_retains_unexpected_displaced_bytes(self):
        code = """
import os, sys
from pathlib import Path
import opencode_legacy as g
target = Path(sys.argv[1])
replace = g._capture_replace
def concurrent(stage, dst, saved):
    update = dst.with_name('update')
    update.write_bytes(b'concurrent vendor')
    update.chmod(0o755)
    update.replace(dst)
    replace(stage, dst, saved)
    os._exit(51)
g._capture_replace = concurrent
g.reconcile(target, check=False)
"""
        cp = subprocess.run([sys.executable, "-B", "-c", code, str(self.path)],
                            cwd=Path(legacy.__file__).parent,
                            env={**os.environ, "HOME": str(self.root), "USERPROFILE": str(self.root)})
        self.assertEqual(cp.returncode, 51)
        with self.assertRaises(ValueError):
            legacy.reconcile(self.path, check=True)
        with self.assertRaisesRegex(ValueError, "adopt"):
            legacy.reconcile(self.path, check=False)
        self.assertEqual(self.path.read_bytes(), b"concurrent vendor")

    @unittest.skipIf(os.name == "nt", "POSIX execution mode")
    def test_nonexecutable_backend_is_not_healthy(self):
        legacy.reconcile(self.path, check=False)
        backend = legacy.guarded_backend(self.path)
        backend.chmod(0o644)
        for check in (True, False):
            with self.assertRaisesRegex(ValueError, "право исполнения"):
                legacy.reconcile(self.path, check=check)
        backend.chmod(0o755)
        self.assertFalse(legacy.reconcile(self.path, check=True))

    def test_changed_package_metadata_with_old_guard_requests_reinstall_not_adoption(self):
        pkg = self.root / "node_modules/@opencode/cli"
        pkg.mkdir(parents=True)
        vendor = pkg / "bin.cjs"
        shutil.copy2(self.path, vendor)
        data = {"name":"@opencode/cli", "bin":{"opencode":"bin.cjs"}, "version":"2.4.1"}
        (pkg / "package.json").write_text(json.dumps(data))
        legacy.reconcile_installation(vendor, check=False)
        (pkg / "package.json").write_text(json.dumps({**data, "version":"2.4.2"}))
        for kwargs in ({"check":True}, {"check":False}, {"check":False, "expected_sha":legacy._digest(vendor)}):
            with self.assertRaisesRegex(ValueError, "Переустановите @opencode/cli@2.4.2"):
                legacy.reconcile_installation(vendor, **kwargs)

    def test_updated_vendor_requires_exact_adoption(self):
        legacy.reconcile(self.path, check=False)
        first = legacy.guarded_backend(self.path)
        original = first.read_bytes()
        new = b"process.exit(42)\n"
        self.path.write_bytes(new)
        sha = hashlib.sha256(new).hexdigest()
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        for check in (False, True):
            with self.assertRaisesRegex(ValueError, "adopt opencode-backend --expected-sha " + sha):
                legacy.reconcile(self.path, check=check)
        with self.assertRaises(ValueError):
            legacy.reconcile(self.path, check=False, expected_sha="0" * 64)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        self.assertTrue(legacy.reconcile(self.path, check=False, expected_sha=sha))
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(legacy.guarded_backend(self.path).read_bytes(), new)
        self.assertFalse(legacy.reconcile(self.path, check=False))

    def test_schema_one_reissued_with_its_existing_backend(self):
        backend, meta = legacy._paths(self.path)
        backend.write_bytes(self.path.read_bytes())
        backend.chmod(0o755)
        self.path.write_bytes(b"old-wrapper")
        meta.write_text(json.dumps({"schema": 1, "path": str(self.path), "backend": legacy._digest(backend),
                                    "guard": legacy._digest(self.path)}))
        self.assertTrue(legacy.reconcile(self.path, check=False))
        self.assertEqual(legacy.guarded_backend(self.path), backend)
        self.assertFalse(legacy.reconcile(self.path, check=False))

    def test_interrupted_adoption_resumes_only_approved_bytes(self):
        for failpoint in ("intent", "backup", "published"):
            with self.subTest(failpoint=failpoint):
                path = self.root / (failpoint + ".cjs")
                path.write_bytes(b"previous")
                path.chmod(0o755)
                legacy.reconcile(path, check=False)
                previous = legacy.guarded_backend(path)
                path.write_bytes(b"approved")
                expected = legacy._digest(path)
                code = """
import os, sys
from pathlib import Path
import opencode_legacy as g
point, filename, sha = sys.argv[1:]
target = Path(filename)
write, publish = g._write_record, g._publish
def checkpoint(*args):
    write(*args)
    if point == 'intent': os._exit(51)
def publish_guard(*args):
    if point == 'backup': os._exit(51)
    publish(*args)
    if point == 'published': os._exit(51)
g._write_record, g._publish = checkpoint, publish_guard
g.reconcile(target, check=False, expected_sha=sha)
"""
                cp = subprocess.run([sys.executable, "-B", "-c", code, failpoint, str(path), expected],
                                    cwd=Path(legacy.__file__).parent,
                                    env={**os.environ, "HOME": str(self.root), "USERPROFILE": str(self.root)})
                self.assertEqual(cp.returncode, 51)
                with self.assertRaises(ValueError):
                    legacy.guarded_backend(path)
                self.assertTrue(legacy.reconcile(path, check=False))
                self.assertEqual(legacy.guarded_backend(path).read_bytes(), b"approved")
                self.assertEqual(previous.read_bytes(), b"previous")
                self.assertFalse(legacy.reconcile(path, check=False))

    @unittest.skipUnless(os.name == "posix", "POSIX alias fixture")
    def test_accepts_alias_inside_home_but_preserves_symlink_leaf_and_refuses_escape(self):
        sub = self.root / "sub"
        sub.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(sub, target_is_directory=True)
        (sub / "cli.cjs").write_bytes(b"test")
        (sub / "cli.cjs").chmod(0o755)
        legacy.reconcile(alias / "cli.cjs", check=False)
        self.assertEqual(legacy.guarded_backend(alias / "cli.cjs").read_bytes(), b"test")
        leaf = self.root / "leaf.cjs"
        leaf.symlink_to(self.path)
        with self.assertRaises(ValueError):
            legacy.reconcile(leaf, check=False)
        with tempfile.TemporaryDirectory() as external:
            (self.root / "outside").symlink_to(external, target_is_directory=True)
            raw = Path(external) / "vendor.js"
            raw.write_bytes(b"external")
            with self.assertRaises(ValueError):
                legacy.reconcile(self.root / "outside" / raw.name, check=False)
            self.assertEqual(list(Path(external).iterdir()), [raw])

    def test_unchanged_backend_fast_path_and_full_check(self):
        legacy.reconcile(self.path, check=False)
        backend = legacy.guarded_backend(self.path)
        with patch.object(legacy, "_digest", wraps=legacy._digest) as digest:
            legacy.guarded_backend(self.path)
            if legacy._stamp(backend) is not None:
                self.assertNotIn((backend,), [c.args for c in digest.call_args_list])
            legacy.reconcile(self.path, check=True)
            self.assertIn((backend,), [c.args for c in digest.call_args_list])
        info = backend.stat()
        backend.write_bytes(b"X" * info.st_size)
        os.utime(backend, ns=(info.st_atime_ns, info.st_mtime_ns))
        with self.assertRaises(ValueError):
            legacy.guarded_backend(self.path)

    def test_interrupted_reissue_will_not_overwrite_unrelated_change(self):
        legacy.reconcile(self.path, check=False)
        first = legacy.guarded_backend(self.path)
        old = first.read_bytes()
        with patch.object(sys, "executable", str(self.root / "different python")), \
                patch.object(legacy, "_publish", side_effect=PermissionError("locked")):
            with self.assertRaises(OSError):
                legacy.reconcile(self.path, check=False)
        self.path.write_bytes(b"unexpected change")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with self.assertRaisesRegex(ValueError, "adopt opencode-backend"):
            legacy.reconcile(self.path, check=False)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
        self.assertEqual(first.read_bytes(), old)

    def test_identity_follows_actual_core_or_bundle_for_either_entry(self):
        import core_identity
        import proxy_tools
        base = {"schema": 1, "owner": "agent-toolchain", "source_ref": "a" * 40}
        for marker in (core_identity.CORE_MARKER, core_identity.BUNDLED_IDENTITY):
            root = self.root / marker
            root.mkdir()
            (root / marker).write_text(json.dumps(base))
            for origin in (None, self.path):
                err = io.StringIO()
                with patch.object(proxy_tools, "__file__", str(root / "proxy_tools.py")), \
                        patch.object(proxy_tools, "socks5_preflight", side_effect=OSError("closed")), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(proxy_tools.launch("opencode", [], guarded=True, legacy_origin=origin), 78)
                self.assertIn("0.3.10.aaaaaaaa", err.getvalue())

    def test_cli_adoption_restores_old_native_and_npm_entrypoints(self):
        core = Path(legacy.__file__).parent
        native = self.root / ".opencode/bin" / ("opencode.exe" if os.name == "nt" else "opencode")
        npm = self.root / "npm"
        package = npm / "node_modules/@opencode/cli"
        package.mkdir(parents=True)
        native.parent.mkdir(parents=True)
        shutil.copy2(sys.executable, native)
        js = package / "cli.cjs"
        js.write_text("#!/usr/bin/env node\nprocess.exit(41)\n")
        js.chmod(0o755)
        (package / "package.json").write_text(json.dumps({"name": "@opencode/cli", "version": "2.4.2", "bin": {"opencode": "cli.cjs"}}))
        if os.name == "nt":
            (npm / "opencode.cmd").write_text('@node "%~dp0node_modules\\@opencode\\cli\\cli.cjs" %*\r\n')
        else:
            (npm / "opencode").symlink_to(js)
        for path, bindir in ((js, npm), (native, native.parent)):
            with self.subTest(path=path), socket.socket() as closed:
                closed.bind(("127.0.0.1", 0))
                env = {**os.environ, "HOME": str(self.root), "USERPROFILE": str(self.root),
                       "PATH": os.pathsep.join([str(bindir), str(Path(shutil.which("node")).parent), os.defpath]),
                       "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1", "AGENT_TOOLCHAIN_SOCKS_PORT": str(closed.getsockname()[1])}
                original = path.read_bytes()
                legacy.reconcile(path, check=False)
                path.write_bytes(original + b"\n")
                entry = [str(core / "toolchainctl.py")] if path == js else [
                    "-c", "import sys,toolchainctl,opencode_legacy as g;"
                    "g._NATIVE_RELEASES[sys.argv[-1]]='2.4.2';sys.exit(toolchainctl.main())"]
                cp = subprocess.run([sys.executable, "-B", *entry, "adopt",
                                     "opencode-backend", "--expected-sha", legacy._digest(path)],
                                    cwd=core, env=env, capture_output=True, timeout=30)
                self.assertEqual(cp.returncode, 0, cp.stderr)
                cp = subprocess.run([str(path)] if path == native else [shutil.which("node"), str(js)],
                                    env=env, capture_output=True, timeout=30)
                self.assertEqual(cp.returncode, 78, cp.stderr)
                self.assertIn(b"SOCKS5", cp.stderr)
