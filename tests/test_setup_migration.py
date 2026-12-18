from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from setup_lib import (  # noqa: E402
    STATE_CONFLICT,
    STATE_OK,
    inspect_repo,
    merge_routerai_config,
    parse_jsonc_object,
    routerai_file_credential,
)


def run_git(*args: str, cwd: Path | None = None) -> None:
    cp = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None,
                        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if cp.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {cp.stderr}")


class JsoncMigrationTests(unittest.TestCase):
    def test_jsonc_parsing_and_merge_preserve_user_settings(self) -> None:
        existing_bytes = b'''{
          // user comment
          "provider": {"routerai": {
            "options": {"baseURL": "https://routerai.ru/api/v1", "apiKey": "{file:/tmp/key.txt}"},
            "models": {"custom/model": {"name": "Custom"}},
          }},
          "model": "custom/model",
          "user_setting": true,
        }'''
        existing, error, has_jsonc = parse_jsonc_object(existing_bytes)
        self.assertIsNone(error)
        self.assertTrue(has_jsonc)
        self.assertEqual(routerai_file_credential(existing or {}), "/tmp/key.txt")

        desired = {
            "$schema": "https://opencode.ai/config.json",
            "provider": {"routerai": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "RouterAI",
                "options": {"baseURL": "https://routerai.ru/api/v1", "apiKey": "{file:/tmp/key.txt}"},
                "models": {"managed/model": {"name": "Managed"}},
            }},
            "model": "managed/model",
            "small_model": "small/model",
        }
        merged, merge_error = merge_routerai_config(existing or {}, desired)
        self.assertIsNone(merge_error)
        self.assertIsNotNone(merged)
        assert merged is not None
        self.assertTrue(merged["user_setting"])
        self.assertEqual(merged["model"], "custom/model")
        self.assertIn("custom/model", merged["provider"]["routerai"]["models"])
        self.assertIn("managed/model", merged["provider"]["routerai"]["models"])
        self.assertEqual(merged["provider"]["routerai"]["options"]["apiKey"], "{file:/tmp/key.txt}")


class CoreMigrationTests(unittest.TestCase):
    def _run_core(self, home: Path, config_dir: Path, stash_dir: Path, credential_dir: Path,
                  *, check: bool = False) -> subprocess.CompletedProcess[str]:
        projects = home / "projects"
        # Existing non-git directories force safe dependency conflicts and prevent network cloning.
        (projects / "ssh_relay").mkdir(parents=True, exist_ok=True)
        (projects / "agent-safe").mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable, str(ROOT / "setup_core.py"),
            "--repo-root", str(ROOT),
            "--config-dir", str(config_dir),
            "--stash-dir", str(stash_dir),
            "--credential-dir", str(credential_dir),
            "--skills-dir", str(home / ".agents" / "skills"),
            "--state-dir", str(home / "state"),
            "--projects-dir", str(projects),
            "--skip-package-install", "--skip-dependency-install",
        ]
        if check:
            cmd.append("--check")
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        return subprocess.run(cmd, text=True, encoding="utf-8", env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_existing_external_credential_is_preserved_without_parallel_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            config_dir.mkdir(parents=True)
            stash_dir.mkdir(parents=True)

            external_key = stash_dir / "api-key-account.txt"
            external_key.write_bytes(b"real-existing-key-bytes\r\n")
            before = hashlib.sha256(external_key.read_bytes()).hexdigest()
            existing = {
                "provider": {"routerai": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "RouterAI",
                    "options": {
                        "baseURL": "https://routerai.ru/api/v1",
                        "apiKey": "{file:" + str(external_key) + "}",
                    },
                    "models": {"custom/model": {"name": "Custom"}},
                }},
                "model": "custom/model",
                "user_setting": True,
            }
            (config_dir / "opencode.jsonc").write_text(json.dumps(existing, indent=2), encoding="utf-8")
            (config_dir / "AGENTS.md").write_text("# User instructions\n\nKeep this line.\n", encoding="utf-8")

            cp = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)  # dependency dirs intentionally conflict
            self.assertEqual(before, hashlib.sha256(external_key.read_bytes()).hexdigest())
            self.assertFalse((credential_dir / "routerai-api-key.txt").exists())

            merged = json.loads((config_dir / "opencode.jsonc").read_text(encoding="utf-8"))
            self.assertTrue(merged["user_setting"])
            self.assertEqual(merged["model"], "custom/model")
            self.assertEqual(merged["provider"]["routerai"]["options"]["apiKey"], "{file:" + str(external_key) + "}")
            self.assertIn("custom/model", merged["provider"]["routerai"]["models"])
            self.assertGreaterEqual(len(merged["provider"]["routerai"]["models"]), 14)

            agents = (config_dir / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Keep this line.", agents)
            self.assertIn("<!-- agent-toolchain:managed:start:v1 -->", agents)
            self.assertIn("<!-- agent-toolchain:managed:end:v1 -->", agents)
            managed_instructions = config_dir / "agent-toolchain" / "managed-instructions.md"
            self.assertTrue(managed_instructions.is_file())
            reference_prefix = "- Before using managed tools or changing machine state, read and follow `"
            referenced_path = agents.split(reference_prefix, 1)[1].split("`", 1)[0]
            self.assertTrue(os.path.samefile(referenced_path, managed_instructions))

            manifest = json.loads((home / "state" / "manifest.json").read_text(encoding="utf-8"))
            cred = manifest["credentials"]["routerai"]
            self.assertEqual(cred["mode"], "external-file")
            self.assertEqual(cred["path"], str(external_key.resolve()))
            self.assertNotIn("sha256", cred)
            agents_owner = manifest["managed_files"]["global AGENTS.md"]
            self.assertEqual(agents_owner["mode"], "bootstrap-block-v1")
            self.assertIn("block_sha256", agents_owner)
            self.assertNotIn("sha256", agents_owner)

    def test_inline_credential_is_preserved_and_no_placeholder_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            config_dir.mkdir(parents=True)
            existing = {
                "provider": {"routerai": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "RouterAI",
                    "options": {
                        "baseURL": "https://routerai.ru/api/v1",
                        "apiKey": "INLINE_SECRET_VALUE_MUST_NOT_BE_PRINTED_OR_MIGRATED",
                    },
                    "models": {},
                }},
            }
            config_path = config_dir / "opencode.jsonc"
            before_bytes = (json.dumps(existing, indent=2) + "\n").encode("utf-8")
            config_path.write_bytes(before_bytes)

            cp = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(cp.returncode, 2)
            self.assertEqual(config_path.read_bytes(), before_bytes)
            self.assertFalse((credential_dir / "routerai-api-key.txt").exists())
            self.assertFalse((stash_dir / "api-key.txt").exists())
            self.assertNotIn("INLINE_SECRET_VALUE", cp.stdout)
            self.assertNotIn("INLINE_SECRET_VALUE", cp.stderr)
            self.assertIn("not a {file:...} reference", cp.stdout)

    def test_fresh_install_uses_profile_credential_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            cp = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)
            canonical = credential_dir / "routerai-api-key.txt"
            self.assertFalse(canonical.exists())
            self.assertFalse((stash_dir / "api-key.txt").exists())
            self.assertIn("ключ RouterAI не настроен", cp.stdout)
            generated = json.loads((config_dir / "opencode.jsonc").read_text(encoding="utf-8"))
            self.assertNotIn("apiKey", generated["provider"]["routerai"]["options"])
            cli = json.loads((config_dir / "cli.json").read_bytes())
            self.assertEqual(cli["session"]["thinking"], "show")
            self.assertEqual(cli["mini"], {"thinking": "show", "tools": "show"})
            agents = (config_dir / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Перед первым вызовом инструмента", agents.split("<!-- agent-toolchain:managed:end:v1 -->")[0])

    def test_cli_progress_merge_is_read_only_on_check_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config = home / ".config" / "opencode"
            config.mkdir(parents=True)
            args = home, config, home / "stash", config / "credentials"
            cli = config / "cli.json"
            original = {
                "plugins": ["./extensions/openfile"],
                "session": {"sidebar": "auto", "thinking": "hide"},
                "mini": {"tools": "hide", "thinking": "show", "work_spinner": "block-squeeze"},
            }
            before = json.dumps(original).encode()
            cli.write_bytes(before)
            if os.name != "nt":
                cli.chmod(0o600)
            checked = self._run_core(*args, check=True)
            self.assertRegex(checked.stdout, r"outdated\s+OpenCode cli\.json")
            self.assertEqual(cli.read_bytes(), before)
            self.assertFalse((home / "state").exists())

            applied = self._run_core(*args)
            self.assertRegex(applied.stdout, r"configured\s+OpenCode cli\.json")
            original["session"]["thinking"] = original["mini"]["tools"] = "show"
            self.assertEqual(json.loads(cli.read_bytes()), original)
            if os.name != "nt":
                self.assertEqual(cli.stat().st_mode & 0o777, 0o600)
            # Local formatting and unrelated changes must survive later upgrades.
            original["theme"] = {"mode": "dark"}
            edited = json.dumps(original).encode()
            cli.write_bytes(edited)
            again = self._run_core(*args)
            self.assertRegex(again.stdout, r"up-to-date\s+OpenCode cli\.json")
            self.assertEqual(cli.read_bytes(), edited)
            self.assertEqual([p.read_bytes() for p in (home / "state").rglob("cli.json")], [before])

    def test_ambiguous_cli_config_stops_before_writes(self) -> None:
        for data in (b'{', b'{"mini":[]}', b'{"session":{}, "session":{}}',
                     b'{"mini":{"tools":"unknown-user-value"}}'):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as td:
                home = Path(td) / "home"
                config = home / ".config" / "opencode"
                config.mkdir(parents=True)
                cli = config / "cli.json"
                cli.write_bytes(data)
                result = self._run_core(home, config, home / "stash", config / "credentials")
                self.assertEqual(result.returncode, 2)
                self.assertRegex(result.stdout, r"modified/conflict\s+OpenCode cli\.json")
                self.assertNotIn("unknown-user-value", result.stdout + result.stderr)
                self.assertEqual(cli.read_bytes(), data)
                self.assertEqual(list(config.iterdir()), [cli])
                self.assertFalse((home / "state").exists())

    def test_missing_managed_key_is_repaired_without_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            credential_dir.mkdir(parents=True)
            key_path = credential_dir / "routerai-api-key.txt"
            key_path.write_text("fixture-key", encoding="utf-8")
            if os.name != "nt":
                key_path.chmod(0o600)

            first = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
            config_path = config_dir / "opencode.jsonc"
            with_key = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                with_key["provider"]["routerai"]["options"]["apiKey"],
                "{file:" + str(key_path.resolve()) + "}",
            )
            key_path.unlink()
            original_bytes = config_path.read_bytes()
            checked = self._run_core(home, config_dir, stash_dir, credential_dir, check=True)
            self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
            self.assertEqual(config_path.read_bytes(), original_bytes)

            repaired = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(repaired.returncode, 2, repaired.stdout + repaired.stderr)
            without_key = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertNotIn("apiKey", without_key["provider"]["routerai"]["options"])
            self.assertFalse(key_path.exists())
            manifest = json.loads((home / "state" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["credentials"]["routerai"]["path"], str(key_path.resolve()))
            stable_bytes = config_path.read_bytes()
            again = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
            self.assertEqual(config_path.read_bytes(), stable_bytes)

            key_path.write_text("fixture-restored-key", encoding="utf-8")
            if os.name != "nt":
                key_path.chmod(0o600)
            restored = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(restored.returncode, 2, restored.stdout + restored.stderr)
            restored_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                restored_config["provider"]["routerai"]["options"]["apiKey"],
                "{file:" + str(key_path.resolve()) + "}",
            )

    def test_modified_config_blocks_automatic_missing_key_repair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            credential_dir.mkdir(parents=True)
            key_path = credential_dir / "routerai-api-key.txt"
            key_path.write_text("fixture-key", encoding="utf-8")
            if os.name != "nt":
                key_path.chmod(0o600)
            first = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
            key_path.unlink()

            config_path = config_dir / "opencode.jsonc"
            changed = json.loads(config_path.read_text(encoding="utf-8"))
            changed["user_setting"] = True
            config_path.write_text(json.dumps(changed, indent=2) + "\n", encoding="utf-8")
            before = config_path.read_bytes()
            attempted = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(attempted.returncode, 2, attempted.stdout + attempted.stderr)
            self.assertEqual(config_path.read_bytes(), before)
            self.assertEqual(
                json.loads(before)["provider"]["routerai"]["options"]["apiKey"],
                "{file:" + str(key_path.resolve()) + "}",
            )

    def test_missing_external_key_reference_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            config_dir = home / ".config" / "opencode"
            stash_dir = home / "projects" / "stash" / "opencode.ai"
            credential_dir = config_dir / "credentials"
            config_dir.mkdir(parents=True)
            external = home / "private" / "routerai.txt"
            config_path = config_dir / "opencode.jsonc"
            config_path.write_text(json.dumps({
                "provider": {"routerai": {"options": {
                    "apiKey": "{file:" + str(external) + "}",
                }}},
            }), encoding="utf-8")
            cp = self._run_core(home, config_dir, stash_dir, credential_dir)
            self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                config["provider"]["routerai"]["options"]["apiKey"],
                "{file:" + str(external) + "}",
            )
            self.assertFalse((credential_dir / "routerai-api-key.txt").exists())


class RepositoryInspectionTests(unittest.TestCase):
    def test_benign_untracked_is_accepted_but_arbitrary_untracked_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seed = root / "seed"
            bare = root / "remote.git"
            work = root / "work"
            run_git("init", "-q", "-b", "main", str(seed))
            run_git("-C", str(seed), "config", "user.email", "test@example.invalid")
            run_git("-C", str(seed), "config", "user.name", "test")
            (seed / "tracked.txt").write_text("tracked\n", encoding="utf-8")
            run_git("-C", str(seed), "add", ".")
            run_git("-C", str(seed), "commit", "-qm", "init")
            run_git("clone", "-q", "--bare", str(seed), str(bare))
            run_git("clone", "-q", "--branch", "main", str(bare), str(work))

            (work / ".agent-safety").mkdir()
            (work / ".agent-safety" / "state.json").write_text("{}\n", encoding="utf-8")
            (work / "local-notes.md").write_text("notes\n", encoding="utf-8")
            state, detail = inspect_repo(work, str(bare), "main")
            self.assertEqual(state, STATE_OK, detail)
            self.assertIn("benign untracked", detail)

            (work / "danger.txt").write_text("not classified as benign\n", encoding="utf-8")
            state, detail = inspect_repo(work, str(bare), "main")
            self.assertEqual(state, STATE_CONFLICT)
            self.assertIn("non-benign untracked", detail)


if __name__ == "__main__":
    unittest.main()
