"""Offline distribution test against an installed previous core in a disposable home."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bootstrap_core as bootstrap
import project_profile_launch as profile
import setup_project_revision as revision
import toolchainctl


# Use the installed updater, ZIP validation, bootstrap, ownership checks and dispatch.
# Replace transport and limit apply to the managed instructions. No system integrations.
UPDATE = """
from pathlib import Path
import os, subprocess, sys
from unittest.mock import patch
core = Path(os.environ["AGENT_TOOLCHAIN_DATA_DIR"]) / "core"
sys.path.insert(0, str(core))
import toolchainctl as ctl
assert Path(ctl.__file__).parent == core
run = subprocess.run
apply = []
def dispatch(argv, **kwargs):
    if argv[-1] != "apply":
        return run(argv, **kwargs)
    assert argv == [sys.executable, "-B", str(core / "toolchainctl.py"), "apply"]
    apply.append(True)
    return run([sys.executable, "-I", "-B", "-c", sys.argv[2]], **kwargs)
with patch.object(ctl, "_resolve_update_sha", return_value="b" * 40), \
        patch.object(ctl, "_urlopen_bytes", return_value=Path(sys.argv[1]).read_bytes()), \
        patch.object(ctl.subprocess, "run", side_effect=dispatch):
    assert ctl.main(["update", "--apply"]) == 0
assert apply == [True]
"""

APPLY = """
import os, sys
from pathlib import Path
core = Path(os.environ["AGENT_TOOLCHAIN_DATA_DIR"]) / "core"
sys.path.insert(0, str(core))
import setup_lib as lib
assert Path(lib.__file__).parent == core
report = lib.Reporter()
lib.reconcile_agents_file(destination=core.parent / "AGENTS.md", template_data=b"# fixture", source_label="fixture",
    manifest={"managed_files": {}}, reporter=report, check=False, force=False, state_dir=core.parent / "state")
assert lib._TOOL_CHOICE_V1.encode() in (core.parent / "AGENTS.md").read_bytes()
"""


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = self.home = Path(temp.name).resolve()
        self.root = home / "workspace"
        self.root.mkdir()
        self.core = home / "data" / "core"
        env = dict(HOME=home, USERPROFILE=home, LOCALAPPDATA=home / "local", XDG_STATE_HOME=home / "state",
                   AGENT_TOOLCHAIN_BIN_DIR=home / "bin", AGENT_TOOLCHAIN_DATA_DIR=home / "data",
                   AGENT_TOOLCHAIN_STATE_DIR=home / "state", XDG_CONFIG_HOME=home / "config",
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        ctx = patch.dict(os.environ, {k: str(v) for k, v in env.items()})
        ctx.start()
        self.addCleanup(ctx.stop)
        self.assertEqual(bootstrap.data_root(), self.core.parent)
        self.assertTrue(profile.revision_location(self.root).is_relative_to(home))

    def command(self, *args, cwd=None):
        proc = subprocess.run([sys.executable, "-B", *args], cwd=cwd or self.root,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        self.assertEqual(proc.returncode, 0, (proc.stderr + proc.stdout)[-2000:])
        return proc.stdout

    def check_installed(self):
        self.assertEqual(bootstrap._owned_core(self.core)["fingerprint"], bootstrap.source_fingerprint(ROOT))
        self.assertEqual(set(profile.revision_sources(self.root)), set(profile.REVISION_PINS))
        result = self.command(self.core / "toolchainctl.py", "project-profile", "revision-status", "--json")
        self.assertEqual(json.loads(result)["status"], "disabled")
        self.assertFalse(profile.revision_location(self.root).exists())
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(toolchainctl._non_elevated(), "requires ordinary user (separate Windows job)")
    def test_clean(self):
        self.command(ROOT / "bootstrap_core.py")
        self.check_installed()
        self.command(ROOT / "bootstrap_core.py")
        self.assertEqual(list(self.core.parent.glob("core.previous.*")), [])
        self.check_installed()

    @unittest.skipUnless(os.environ.get("PREVIOUS_CORE_FIXTURE"), "requires previous checkout")
    def test_upgrade(self):
        self.assertTrue(toolchainctl._non_elevated())
        previous = Path(os.environ["PREVIOUS_CORE_FIXTURE"]).resolve()
        self.command(previous / "bootstrap_core.py")
        self.assertFalse((self.core / "setup_project_revision.py").exists())
        user = self.core.parent / "AGENTS.md"
        user.write_bytes(b"# User notes\n")
        archive = self.home / "source.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
            for name, file in bootstrap._iter_source_files(ROOT):
                out.write(file, "source/" + name)
        for _ in range(2):
            self.command("-I", "-c", UPDATE, archive, APPLY)
            self.check_installed()
            self.assertTrue(user.read_bytes().startswith(b"# User notes\n"))
            self.assertEqual(user.read_bytes().count("## Выбор инструмента чтения".encode()), 1)
            saved, = self.core.parent.glob("core.previous.*")
            self.assertEqual((saved / "toolchainctl.py").read_bytes(), (previous / "toolchainctl.py").read_bytes())
            self.assertEqual(bootstrap._owned_core(self.core)["source_ref"], "b" * 40)

    def test_unknown_folder_untouched(self):
        place = profile.revision_location(self.root)
        place.mkdir(parents=True)
        note = place / "notes"
        note.write_bytes(b"other")
        with self.assertRaises((OSError, ValueError, RuntimeError)):
            revision.withdraw(self.root)
        self.assertEqual(note.read_bytes(), b"other")

    def test_incompatible_before_metadata_or_processes(self):
        import argparse
        import contextlib
        import io
        args = argparse.Namespace(profile_action="revision-preview", workspace=self.root,
                                  repository="repo", profile_json=True)
        def refused(reason):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                self.assertEqual(revision.run(args), 2)
            self.assertEqual(json.loads(stream.getvalue()), dict(schema=1, mode="revision-preview",
                                                                status="unverified", reason=reason))

        with patch.object(revision, "_installed_launcher", side_effect=AssertionError), patch.object(
                revision.git, "revision_conditions", side_effect=AssertionError):
            with patch.object(revision.hashlib, "file_digest", None, create=True):
                refused("python_digest")
            (self.root / "repo").mkdir()
            with patch.object(revision.hashlib, "file_digest", create=True), patch.object(
                    revision.WorkspaceTrustProvider, "lookup", return_value=None):
                refused("git_read")
            with patch.object(revision.hashlib, "file_digest", create=True), patch.object(
                    revision.WorkspaceTrustProvider, "lookup", return_value={"scopes": ["git_read"]}), patch.object(
                    profile, "active", return_value=True):
                refused("profile_conflict")
        self.assertFalse(profile.revision_location(self.root).exists())

    def test_invalid_names_before_probe(self):
        with patch.object(revision, "_installed_launcher", side_effect=AssertionError):
            for name in ("..", "aux", "test/", "x\n", "a.b", "con", "d:repo", "a" * 64):
                with self.assertRaises(ValueError):
                    revision.inspect(self.root, name)


if __name__ == "__main__":
    unittest.main()
