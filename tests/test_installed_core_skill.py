"""Exercise check/apply from a staged core without a development checkout."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bootstrap_core as bootstrap  # noqa: E402

SKILL = Path("remote-long-running") / "SKILL.md"

# Run the installed CLI in a clean interpreter. Keep package managers, external
# tool downloads and Windows user PATH reconciliation outside this test.
RUN_CORE = r"""
from pathlib import Path
import sys
from unittest import mock

core = Path(sys.argv[1])
sys.path.insert(0, str(core))
import toolchainctl

for module in (toolchainctl, toolchainctl.setup_core):
    if Path(module.__file__).resolve().parent != core:
        raise RuntimeError("loaded code outside the installed core")

with mock.patch.object(toolchainctl, "_managed_phase", return_value=0), \
     mock.patch.object(toolchainctl.setup_core, "reconcile_npm"):
    raise SystemExit(toolchainctl.main([sys.argv[2]]))
"""


def snapshot(root: Path) -> dict:
    entries = {}
    for path in root.rglob("*"):
        info = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        entries[path.relative_to(root)] = (info.st_mode, info.st_mtime_ns, digest)
    return entries


class InstalledCoreSkillTests(unittest.TestCase):
    def stage(self, version: str) -> bytes:
        with tempfile.TemporaryDirectory(dir=self.root) as td:
            source = Path(td)
            bootstrap._copy_payload(ROOT, source, bootstrap.source_fingerprint(ROOT))
            skill = source / "skills" / SKILL
            desired = skill.read_bytes() + f"\nRelease {version}\n".encode()
            skill.write_bytes(desired)
            core = self.root / "installed" / "core"
            if core.exists():
                core.rename(core.with_name("previous"))
            bootstrap._copy_payload(source, core, bootstrap.source_fingerprint(source))
        self.assertFalse(source.exists())
        self.assertIsNotNone(bootstrap._owned_core(core))
        self.core = core
        return desired

    def command(self, action: str) -> str:
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            AGENT_TOOLCHAIN_STATE_DIR=str(self.root / "state"),
            OPENCODE_SKILLS_DIR=str(self.skills),
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", RUN_CORE, str(self.core), action],
            cwd=self.root, env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def assert_skill(self, desired: bytes) -> None:
        self.assertEqual((self.skills / SKILL).read_bytes(), desired)
        self.assertEqual(snapshot(self.personal), self.personal_before)
        manifest = json.loads((self.root / "state" / "manifest.json").read_text(encoding="utf-8"))
        managed = manifest["managed_files"]
        record = managed["skill remote-long-running"]
        self.assertEqual(record["path"], str(self.skills / SKILL))
        self.assertEqual(record["source"], "opencode_setup:skills/remote-long-running/SKILL.md")
        self.assertEqual(record["sha256"], hashlib.sha256(desired).hexdigest())
        self.assertNotIn("skill personal", managed)
        for entry in managed.values():
            if "path" in entry:
                self.assertFalse(Path(entry["path"]).is_relative_to(self.personal))

    def test_check_update_and_repeat_preserve_personal_skill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td).resolve()
            self.skills = self.root / "skills"
            self.personal = self.skills / "personal"
            self.personal.mkdir(parents=True)
            (self.personal / "SKILL.md").write_bytes(b"---\nname: personal\ndescription: Local\n---\n")
            (self.personal / "notes.txt").write_bytes(b"private notes\r\n")
            self.personal_before = snapshot(self.personal)

            first = self.stage("v1")
            self.command("apply")
            self.assert_skill(first)

            second = self.stage("v2")
            before = snapshot(self.root)
            report = self.command("check")
            self.assertRegex(report, r"outdated\s+skill remote-long-running")
            self.assertEqual(snapshot(self.root), before)
            self.assert_skill(first)

            self.command("apply")
            self.assert_skill(second)
            updated = snapshot(self.root)
            self.command("apply")
            self.assertEqual(snapshot(self.root), updated)
            self.assert_skill(second)
