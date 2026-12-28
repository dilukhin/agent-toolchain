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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bootstrap_core as bootstrap  # noqa: E402
import setup_builtin_skills as bundles  # noqa: E402
import toolchainctl  # noqa: E402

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

for module in (toolchainctl, toolchainctl.setup_core, toolchainctl.setup_core.bundles):
    if Path(module.__file__).resolve().parent != core:
        raise RuntimeError("loaded code outside the installed core")

if sys.argv[3] == "after-first-write":
    import os
    bundles = toolchainctl.setup_core.bundles
    write = bundles.atomic_write

    def stop_after_write(path, data):
        write(path, data)
        os._exit(78)

    bundles.atomic_write = stop_after_write

if sys.argv[3] == "interrupt":
    import os
    bundles = toolchainctl.setup_core.bundles
    save = bundles.save_manifest

    def interrupt(path, data):
        if bundles.PENDING not in data:
            os._exit(79)  # Files published, ownership not yet committed.
        save(path, data)

    bundles.save_manifest = interrupt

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

    def command(self, action: str, expected: int = 0, mode: str = "normal") -> str:
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            AGENT_TOOLCHAIN_STATE_DIR=str(self.root / "state"),
            OPENCODE_SKILLS_DIR=str(self.skills),
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", RUN_CORE, str(self.core), action, mode],
            cwd=self.root, env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr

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

    def stage_bundle(self, members: dict[str, bytes]) -> None:
        with tempfile.TemporaryDirectory(dir=self.root) as td:
            source = Path(td)
            bootstrap._copy_payload(ROOT, source, bootstrap.source_fingerprint(ROOT))
            index = source / bundles.INDEX
            index.write_text(json.dumps({"schema": 1, "skills": {"sample": list(members)}}), encoding="utf-8")
            for name, content in {**members, "unlisted.txt": b"not shipped"}.items():
                path = source / "skills" / "sample" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            self.core = self.root / "installed" / "core"
            if self.core.exists():
                self.core.rename(self.core.with_name("previous"))
            fingerprint = bootstrap.source_fingerprint(source)
            bootstrap._copy_payload(source, self.core, fingerprint)
        self.assertFalse(source.exists())
        marker = bootstrap._owned_core(self.core)
        self.assertIsNotNone(marker)
        self.assertEqual(toolchainctl._installed_core_fingerprint_from_payload(self.core, marker["payload"]),
                         fingerprint)
        payload = {item["path"] for item in marker["payload"]}
        self.assertIn(bundles.INDEX, payload)
        self.assertEqual({name for name in payload if name.startswith("skills/sample/")},
                         {f"skills/sample/{name}" for name in members})

    def assert_bundle(self, members: dict[str, bytes]) -> None:
        manifest = json.loads((self.root / "state/manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn(bundles.PENDING, manifest)
        records = {key: value for key, value in manifest["managed_files"].items() if key.startswith(bundles.PREFIX)}
        expected = {}
        for name, content in members.items():
            dest = self.skills / "sample" / name
            self.assertEqual(dest.read_bytes(), content)
            expected[f"builtin skill sample/{name}"] = {
                "path": str(dest), "source": f"opencode_setup:skills/sample/{name}",
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        self.assertEqual(records, expected)

    def test_installed_bundle_check_conflict_resume_and_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td).resolve()
            self.skills = self.root / "skills"
            skill = self.skills / "sample"
            first = {"SKILL.md": b"---\nname: sample\ndescription: Test\n---\n",
                     "tools/read.py": b"print(1)\n", "examples/project.json": b"{}\n"}
            second = {"SKILL.md": first["SKILL.md"], "tools/read.py": b"print(2)\n"}
            self.stage_bundle(first)
            before = snapshot(self.root)
            self.assertIn("builtin skill sample/tools/read.py", self.command("check"))
            self.assertEqual(snapshot(self.root), before)
            self.command("apply", 79, "interrupt")
            self.command("apply")
            self.assert_bundle(first)
            personal = skill / "examples/notes.txt"
            personal.write_bytes(b"personal\r\n")
            personal_time = personal.stat().st_mtime_ns

            self.stage_bundle(second)
            for name in ("tools/read.py", "examples/project.json"):
                with self.subTest(modified=name):
                    (skill / name).write_bytes(b"local edit")
                    before = snapshot(self.root)
                    self.assertIn("modified/conflict", self.command("apply", 2))
                    self.assertEqual(snapshot(self.root), before)
                    (skill / name).write_bytes(first[name])
            before = snapshot(self.root)
            report = self.command("check")
            self.assertRegex(report, r"outdated\s+builtin skill sample/tools/read.py")
            self.assertRegex(report, r"outdated\s+builtin skill sample/examples/project.json")
            self.assertEqual(snapshot(self.root), before)
            self.assert_bundle(first)

            self.command("apply", 79, "interrupt")
            self.assertFalse((skill / "examples/project.json").exists())
            self.assertEqual((skill / "tools/read.py").read_bytes(), second["tools/read.py"])
            before = snapshot(self.root)
            self.command("check")
            self.assertEqual(snapshot(self.root), before)
            self.command("apply")
            self.assert_bundle(second)
            self.assertEqual(personal.read_bytes(), b"personal\r\n")
            self.assertEqual(personal.stat().st_mtime_ns, personal_time)
            before = snapshot(self.root)
            self.command("apply")
            self.assertEqual(snapshot(self.root), before)
            self.assert_bundle(second)

    def test_bad_index_rejected_before_staging_or_replacing_installed_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td).resolve()
            self.stage_bundle({"SKILL.md": b"---\nname: sample\ndescription: Test\n---\n"})
            source = self.root / "source"
            bootstrap._copy_payload(self.core, source, bootstrap.source_fingerprint(self.core))
            for schema, extra in ((2, []), (True, []), (1, ["../x"]), (1, ["/x"]),
                                  (1, ["C:/x"]), (1, ["tools\\x"]), (1, ["con.py"]),
                                  (1, ["SKILL.md"]), (1, ["skill.md"]), (1, ["a", "a/b"]),
                                  (1, ["Tools/x", "tools/y"])):
                with self.subTest(schema=schema, extra=extra):
                    data = {"schema": schema, "skills": {"sample": ["SKILL.md", *extra]}}
                    (source / bundles.INDEX).write_text(json.dumps(data), encoding="utf-8")
                    before = snapshot(self.root)
                    with self.assertRaises(RuntimeError):
                        bootstrap._copy_payload(source, self.root / "stage", "0" * 64)
                    self.assertEqual(snapshot(self.root), before)
            self.assertIsNotNone(bootstrap._owned_core(self.core))

    def test_unowned_identical_file_and_intermediate_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td).resolve()
            self.skills = self.root / "skills"
            self.stage_bundle({"SKILL.md": b"---\nname: sample\ndescription: Test\n---\n",
                               "tools/read.py": b"same"})
            tools = self.skills / "sample/tools"
            tools.mkdir(parents=True)
            existing = tools / "read.py"
            existing.write_bytes(b"same")
            self.command("apply")
            managed = json.loads((self.root / "state/manifest.json").read_text(encoding="utf-8"))["managed_files"]
            self.assertNotIn("builtin skill sample/tools/read.py", managed)
            existing.write_bytes(b"personal")
            before = snapshot(self.root)
            self.command("apply", 2)
            self.assertEqual(snapshot(self.root), before)
            outside = self.root / "outside"
            tools.rename(outside)
            try:
                tools.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Directory symlink unavailable: {exc}")
            before = snapshot(self.root)
            self.assertIn("Ссылка", self.command("apply", 2))
            self.assertEqual(snapshot(self.root), before)
            self.assertEqual((outside / "read.py").read_bytes(), b"personal")

    def test_missing_index_or_marker_blocks_check_and_apply(self) -> None:
        for missing in (bundles.INDEX, bootstrap.CORE_MARKER):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as td:
                self.root = Path(td).resolve()
                self.skills = self.root / "skills"
                self.stage_bundle({"SKILL.md": b"---\nname: sample\ndescription: Test\n---\n",
                                   "tools/read.py": b"original"})
                if missing == bootstrap.CORE_MARKER:
                    self.command("apply")
                    (self.core / "skills/sample/tools/read.py").write_bytes(b"changed")
                (self.core / missing).unlink()
                before = snapshot(self.root)
                for command in ("check", "apply"):
                    self.command(command, 2)
                    self.assertEqual(snapshot(self.root), before)

    def test_resume_cannot_claim_a_personal_file_after_interruption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td).resolve()
            self.skills = self.root / "skills"
            first = {"SKILL.md": b"---\nname: sample\ndescription: Test\n---\n", "tools/read.py": b"same"}
            self.stage_bundle(first)
            self.command("apply", 78, "after-first-write")
            skill = self.skills / "sample"
            self.assertTrue((skill / "SKILL.md").is_file())
            personal = skill / "tools/read.py"
            self.assertFalse(personal.exists())
            personal.parent.mkdir()
            personal.write_bytes(first["tools/read.py"])
            stamp = personal.stat().st_mtime_ns
            self.command("apply")
            managed = json.loads((self.root / "state/manifest.json").read_bytes())["managed_files"]
            self.assertNotIn("builtin skill sample/tools/read.py", managed)
            self.assertNotIn("builtin skill sample/SKILL.md", managed)
            self.stage_bundle({"SKILL.md": first["SKILL.md"]})
            self.command("apply")
            self.assertEqual(personal.read_bytes(), first["tools/read.py"])
            self.assertEqual(personal.stat().st_mtime_ns, stamp)

    def test_prepayload_cli_fingerprint_stays_independent_of_new_module(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            core = Path(td).resolve() / "core"
            bootstrap._copy_payload(ROOT, core, bootstrap.source_fingerprint(ROOT))
            (core / "setup_builtin_skills.py").unlink()
            old_files = tuple(path for path in bootstrap.REQUIRED_FILES if path != "setup_builtin_skills.py")
            digest = bootstrap._fingerprint_files(bootstrap._iter_contract_files(core, old_files, bootstrap.REQUIRED_TREES))
            marker = {"schema": 1, "owner": "agent-toolchain", "fingerprint": digest}
            path = core / bootstrap.CORE_MARKER
            path.write_text(json.dumps(marker), encoding="utf-8")
            before = snapshot(core)
            with mock.patch.object(toolchainctl, "__file__", str(core / "toolchainctl.py")):
                self.assertEqual(toolchainctl._owned_installed_core(), marker)
            self.assertEqual(snapshot(core), before)
