"""Проверка чтения Git в одноразовых каталогах без пользовательских настроек."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import project_git_status as reader
from setup_manifest import empty_manifest
from setup_workspace_trust import _change, REGISTRY_NAME
from toolchain_state import canonical_state_dir


class Status(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root = home / "repo"
        self.root.mkdir()
        isolated = {k: v for k, v in os.environ.items() if k in {"SYSTEMROOT", "WINDIR", "PATH"}}
        isolated.update(HOME=str(home), USERPROFILE=str(home), XDG_STATE_HOME=str(home), LOCALAPPDATA=str(home),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        env = patch.dict(os.environ, isolated, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.state = canonical_state_dir()
        self.assertTrue(self.state.is_relative_to(home))
        self.state.mkdir(parents=True)
        (self.state / "manifest.json").write_text(json.dumps(empty_manifest()))
        self.git("init", "-q", "--initial-branch=sample-branch")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "fixture")
        (self.root / "sample.txt").write_text("sample\n")
        _change(self.state, "add", str(self.root), ["git_read"])
        self.args = reader.prepare(self.root)
        self.record = self.args["binding"]

    def git(self, *args):
        return subprocess.check_output([str(reader.executable()), *args], cwd=self.root, timeout=15)

    def invoke(self, mode="short"):
        return reader.read_status(self.root, self.record, mode)

    def blocked(self, mode="short"):
        with patch.object(reader, "run_bounded") as run:
            with self.assertRaises((ValueError, OSError)):
                self.invoke(mode)
            run.assert_not_called()

    def test_reader_digest(self):
        self.assertEqual(self.args["digest"], "1bda355050ac59eb947a3895b992f2dfdd2782252a684c8b50f961a16ff168a7")

    def test_identity_roundtrip(self):
        for name in ("meta", "objects", "git"):
            self.assertRegex(self.record[name], r"^\d+:\d+$")
        with patch.object(Path, "lstat") as probe, patch.object(Path, "resolve", return_value=self.root):
            probe.return_value.st_file_attributes = 0
            probe.return_value.st_mode = 0o040755
            probe.return_value.st_ino = 2**63 + 1
            probe.return_value.st_dev = 1
            self.assertEqual(reader.identity(self.root, directory=True), "1:9223372036854775809")

    def test_isolated_process(self):
        index = (self.root / ".git/index").read_bytes()
        for mode, prefix in (("short", ""), ("branch", "## sample-branch\n")):
            data = json.dumps({"binding": self.record, "mode": mode}).encode()
            output = subprocess.check_output([self.args["python"], "-I", "-B", "-S", self.args["reader"]],
                                             cwd=self.root, input=data, timeout=20)
            self.assertEqual(json.loads(output), {"text": prefix + "?? sample.txt"})
        self.assertEqual(index, (self.root / ".git/index").read_bytes())

    def test_config_ignored(self):
        (self.root / ".git/config").write_text("[include]\n path = absent\n[status]\n showUntrackedFiles = no\n")
        with patch.dict(os.environ, {"GIT_DIR": "absent", "PATH": "", "GIT_CONFIG_COUNT": "2"}):
            self.assertEqual(self.invoke(), "?? sample.txt")

    def test_staged_and_modified(self):
        self.git("add", "sample.txt")
        self.assertEqual(self.invoke(), "A  sample.txt")
        (self.root / "sample.txt").write_text("changed\n")
        self.assertEqual(self.invoke(), "AM sample.txt")

    def test_crlf_and_exclude(self):
        self.git("config", "core.autocrlf", "true")
        (self.root / ".git/info/exclude").write_bytes(b"extra.txt\n")
        (self.root / "extra.txt").write_text("extra\n")
        sample = self.root / "sample.txt"
        sample.write_bytes(b"sample\r\n")
        self.git("add", "sample.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-q", "-m", "fixture")
        self.git("pack-refs", "--all")
        sample.write_bytes(b"sample\r\n")
        self.assertEqual(self.invoke("branch"), "## sample-branch")
        sample.write_bytes(b"revised\r\n")
        self.assertEqual(self.invoke(), " M sample.txt")

    def test_matches_local_git(self):
        def compare():
            index = self.root / ".git/index"
            original = index.read_bytes()
            for mode in ("short", "branch"):
                flags = ["--branch"] if mode == "branch" else []
                raw = self.git("--no-optional-locks", "status", "--short", "-z", *flags)
                expected = "\n".join(raw.decode("utf-8").split("\0")[:-1])
                self.assertEqual(self.invoke(mode), expected)
            self.assertEqual(index.read_bytes(), original)

        compare()
        self.git("add", "sample.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-q", "-m", "fixture")
        compare()
        (self.root / "sample.txt").write_bytes(b"edited\n")
        other = self.root / "ещё один файл.txt"
        other.write_bytes(b"first\n")
        self.git("add", other.name)
        other.write_bytes(b"second\n")
        (self.root / "extra file.txt").write_bytes(b"untracked\n")
        compare()
        (self.root / "sample.txt").unlink()
        self.git("pack-refs", "--all")
        compare()

    def test_protected_component(self):
        for name in ("AgEnTs.md", "claude.MD", "module.key", "backup.env", "old.pfx"):
            with self.subTest(name=name):
                for tail in ("/", "/ordinary.txt"):
                    raw = ("?? sample.txt\0?? folder/" + name + tail + "\0").encode()
                    with self.assertRaises(ValueError):
                        reader.display(raw, False, b"")
        self.git("checkout", "-q", "-b", "feature/AGENTS.md/fixture")
        self.blocked("branch")

    def test_local_rules(self):
        meta = self.root / ".git"
        (meta / "config").write_bytes(b"[core]\n autocrlf = input\n hooksPath = absent\n"
                                      b"[filter \"fixture\"]\n clean = absent\n[include]\n path = absent\n")
        data, _ = reader.local_rules(meta)
        self.assertIn(b"autocrlf = input", data)
        self.assertNotIn(b"absent", data)
        (meta / "config").write_bytes(b"[core]\n autocrlf = other\n")
        self.blocked()

    def test_trust(self):
        _change(self.state, "update", str(self.root), ["test"])
        self.blocked()
        _change(self.state, "update", str(self.root), ["git_read"])
        self.assertEqual(self.invoke(), "?? sample.txt")
        _change(self.state, "remove", str(self.root))
        self.blocked()
        (self.state / REGISTRY_NAME).write_text("{")
        self.blocked()

    def test_replaced(self):
        self.root.rename(self.root.with_name("old"))
        self.root.mkdir()
        self.blocked()

    def test_arguments_and_files(self):
        for mode in ("status", "--ignored", None, "branch --ignored", {}):
            self.blocked(mode)
        for name in (".git/index.lock", ".git/config.worktree", ".gitmodules", ".git/objects/info/alternates"):
            path = self.root / name
            path.touch(exist_ok=False)
            self.blocked()
            path.unlink()
        self.record["sha256"] = "0" * 64
        self.blocked()

    def test_private_output(self):
        for row in (b"?? .env\0", b"?? path/sample.pem\0", b"?? folder/token.txt\0", b"?? a\nb\0",
                    b"?? file", b"?? item\0" * 513):
            with self.assertRaises(ValueError):
                reader.display(row, False, b"")

    def test_revoked_during_read(self):
        def revoke(*args):
            _change(self.state, "remove", str(self.root))
            return b"?? sample.txt\0"
        with patch.object(reader, "run_bounded", side_effect=revoke):
            with self.assertRaises(ValueError):
                self.invoke()


if __name__ == "__main__":
    unittest.main()
