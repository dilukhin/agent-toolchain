from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import opencode_legacy as legacy
import opencode_winlock as locks


class GuardMigrationTests(unittest.TestCase):
    def test_locked_publish_leaves_original_and_retry_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            path = Path(tmp).resolve() / "opencode.cjs"
            original = b"process.exit(41)\n"
            path.write_bytes(original)
            with patch.object(legacy, "_publish", side_effect=PermissionError("in use")), self.assertRaises(OSError):
                legacy.reconcile(path, check=False)
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(ValueError):
                legacy.reconcile(path, check=True)
            self.assertTrue(legacy.reconcile(path, check=False))
            backend = legacy.guarded_backend(path)
            self.assertEqual(backend.read_bytes(), original)
            self.assertFalse(legacy.reconcile(path, check=False))
            backend.write_text("modified")
            with self.assertRaises(ValueError):
                legacy.guarded_backend(path)

    def test_diagnostic_distinguishes_permission_from_sharing(self):
        path = Path("opencode.exe")
        with patch.object(locks, "file_users", side_effect=OSError("unavailable")):
            for code in (5, 32, 33, 1224):
                exc = PermissionError("test")
                exc.winerror = code
                detail = locks.explain_guard_file_error(path, exc)
                self.assertIn("не определён", detail)
                self.assertEqual("консоль администратора" in detail, code == 5)
            for code in (740, 1314):
                exc = PermissionError("test")
                exc.winerror = code
                self.assertIn("нехватке привилегий", locks.explain_guard_file_error(path, exc))

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Bash and an ELF executable")
    def test_already_running_shell_uses_guard_at_its_cached_path(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            root = Path(tmp)
            path = root / ".opencode/bin/opencode"
            path.parent.mkdir(parents=True)
            shutil.copy2("/bin/true", path)
            env = {**os.environ, "HOME": tmp, "PATH": f"{path.parent}:/usr/bin:/bin",
                   "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                   "AGENT_TOOLCHAIN_SOCKS_PORT": str(unavailable.getsockname()[1])}
            with subprocess.Popen(["/bin/bash", "--noprofile", "--norc"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as shell:
                try:
                    shell.stdin.write('opencode; hash -t opencode\n')
                    shell.stdin.flush()
                    self.assertEqual(shell.stdout.readline().rstrip(), str(path))
                    with patch.object(Path, "home", return_value=root):
                        legacy.reconcile(path, check=False)
                    out, err = shell.communicate('hash -t opencode; opencode --version; exit $?\n', timeout=10)
                    self.assertEqual(out.strip(), str(path))
                    self.assertEqual(shell.returncode, 78, err)
                    self.assertIn("SOCKS5", err)
                finally:
                    if shell.poll() is None:
                        shell.stdin.close()

    @unittest.skipUnless(os.name == "nt", "requires real NT file sharing and Restart Manager")
    def test_windows_holder_is_reported_and_after_release_same_path_runs_guard(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            path = Path(tmp).resolve() / "opencode.exe"
            shutil.copy2(sys.executable, path)
            # CRT open on Windows does not grant FILE_SHARE_DELETE. Keep the child alive until ACK.
            child_code = "import sys\nwith open(sys.argv[1], 'rb') as f:\n print('ready', flush=True)\n sys.stdin.readline()"
            with subprocess.Popen([sys.executable, "-c", child_code, str(path)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as child:
                try:
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    with patch.object(Path, "home", return_value=path.parent), self.assertRaises(OSError) as failure:
                        legacy.reconcile(path, check=False)
                    self.assertEqual(path.read_bytes(), Path(sys.executable).read_bytes())
                    detail = locks.explain_guard_file_error(path, failure.exception)
                    self.assertIn(f"PID {child.pid}", detail)
                finally:
                    child.communicate("\n", timeout=10)
            with patch.object(Path, "home", return_value=path.parent):
                self.assertTrue(legacy.reconcile(path, check=False))
            env = {**os.environ, "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                   "AGENT_TOOLCHAIN_SOCKS_PORT": str(unavailable.getsockname()[1])}
            cp = subprocess.run([str(path), "--version"], env=env, capture_output=True, timeout=15)
            self.assertEqual(cp.returncode, 78, cp.stderr)
            self.assertIn(b"SOCKS5", cp.stderr)

    @unittest.skipUnless(os.name == "nt", "requires Windows FileRenameInfoEx")
    def test_shared_open_handle_survives_rename_but_new_opens_get_guard(self):
        import ctypes as c
        from ctypes import wintypes as w
        import msvcrt
        with tempfile.TemporaryDirectory() as tmp:
            old, stage = Path(tmp) / "opencode.exe", Path(tmp) / "new.exe"
            old.write_bytes(b"old")
            stage.write_bytes(b"guard")
            k = c.WinDLL("kernel32.dll", use_last_error=True)
            k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
            k.CreateFileW.restype = w.HANDLE
            handle = k.CreateFileW(str(old), 0x80000000, 7, None, 3, 0, None)
            if handle == c.c_void_p(-1).value:
                raise c.WinError(c.get_last_error())
            with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb") as existing:
                # Enter the retry branch regardless of whether this Windows build
                # already permits replacing this handle with the default API.
                error = PermissionError("sharing violation")
                error.winerror = 32
                with patch.object(Path, "replace", side_effect=error), \
                        patch.object(locks, "replace_open_file", wraps=locks.replace_open_file) as retry:
                    legacy._publish(stage, old, legacy._digest(old))
                retry.assert_called_once_with(stage, old)
                self.assertEqual(existing.read(), b"old")
                self.assertEqual(old.read_bytes(), b"guard")

    @unittest.skipUnless(os.name == "nt", "requires already-running cmd.exe and PowerShell")
    def test_windows_shells_started_before_apply_use_native_guard(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as unavailable:
            root = Path(tmp).resolve()
            path = root / "opencode.exe"
            shutil.copy2(sys.executable, path)
            unavailable.bind(("127.0.0.1", 0))
            system = Path(os.environ["SystemRoot"]) / "System32"
            env = {**os.environ, "PATH": f"{root};{system}", "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                   "AGENT_TOOLCHAIN_SOCKS_PORT": str(unavailable.getsockname()[1])}
            commands = [
                [str(system / "cmd.exe"), "/d", "/q", "/c", "where opencode && set /p ack= && opencode --version"],
                [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile", "-Command",
                 "$p=(Get-Command opencode).Source; [Console]::WriteLine($p); "
                 "[void][Console]::ReadLine(); & $p --version; exit $LASTEXITCODE"],
            ]
            children = []
            try:
                for command in commands:
                    child = subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    children.append(child)
                    self.assertEqual(Path(child.stdout.readline().strip()), path)
                with patch.object(Path, "home", return_value=root):
                    legacy.reconcile(path, check=False)
                for child in children:
                    _, err = child.communicate("continue\n", timeout=20)
                    self.assertEqual(child.returncode, 78, err)
                    self.assertIn("SOCKS5", err)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait()


if __name__ == "__main__":
    unittest.main()
