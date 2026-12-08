"""Offline, disposable npm upgrade against the real inherited OpenCode entrypoint."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import opencode_legacy
import setup_inventory
import setup_managed_tools
import setup_runtime
import toolchainctl
from setup_tools import parse_tool_specs
from setup_manifest import empty_manifest
from setup_lib import Reporter, STATE_CONFIGURED, STATE_CONFLICT


def _archive(destination: Path, version: str) -> None:
    """Create a minimal npm tarball with an observable, never-approved vendor bin."""
    metadata = json.dumps({
        "name": "@opencode/cli",
        "version": version,
        "bin": {"opencode": "cli.cjs"},
    }).encode()
    vendor = (
        "#!/usr/bin/env node\n"
        "const fs = require('node:fs');\n"
        f"fs.appendFileSync(process.env.VENDOR_LAUNCH_LOG, {json.dumps(version + chr(10))});\n"
        "process.exit(41);\n"
    ).encode()
    with tarfile.open(destination, "w:gz") as archive:
        for name, payload, mode in (
            ("package/package.json", metadata, 0o644),
            ("package/cli.cjs", vendor, 0o755),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = mode
            archive.addfile(info, io.BytesIO(payload))


class NpmReinstallE2E(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.prefix = self.home / "npm"
        self.prefix.mkdir()
        self.cache = self.root / "npm-cache"
        self.cache.mkdir()
        self.log = self.root / "vendor-launches.log"
        self.first = self.root / "cli-2.4.1.tgz"
        self.second = self.root / "cli-2.4.2.tgz"
        _archive(self.first, "2.4.1")
        _archive(self.second, "2.4.2")
        self.npm = shutil.which("npm")
        self.node = shutil.which("node")
        if not self.npm or not self.node:
            self.skipTest("real npm and node are needed for the offline E2E")
        self.bin = self.prefix if os.name == "nt" else self.prefix / "bin"
        self.bin.mkdir(exist_ok=True)
        self.public = self.bin / ("opencode.cmd" if os.name == "nt" else "opencode")
        # This is deliberately the inherited PATH, not a newly published proxy path.
        self.env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": os.pathsep.join((str(self.bin), str(Path(self.node).parent),
                                     str(Path(self.npm).parent), os.defpath)),
            "npm_config_prefix": str(self.prefix),
            "npm_config_cache": str(self.cache),
            "npm_config_userconfig": str(self.root / "empty-user.npmrc"),
            "npm_config_globalconfig": str(self.root / "empty-global.npmrc"),
            "npm_config_offline": "true",
            "npm_config_ignore_scripts": "true",
            "npm_config_audit": "false",
            "npm_config_fund": "false",
            "npm_config_update_notifier": "false",
            "VENDOR_LAUNCH_LOG": str(self.log),
            "AGENT_TOOLCHAIN_BIN_DIR": str(self.bin),
            "AGENT_TOOLCHAIN_DATA_DIR": str(self.root / "toolchain-data"),
            "AGENT_TOOLCHAIN_STATE_DIR": str(self.root / "toolchain-state"),
        }
        if os.name == "nt":
            self.env.update({key: os.environ[key] for key in
                             ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT") if key in os.environ})
            self.env.update({"TEMP": str(self.root), "TMP": str(self.root)})
        (self.root / "empty-user.npmrc").write_text("")
        (self.root / "empty-global.npmrc").write_text("")
        environment = patch.dict(os.environ, self.env)
        environment.start()
        self.addCleanup(environment.stop)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def _npm_install(self, archive: Path) -> None:
        cp = subprocess.run(
            [self.npm, "install", "-g", str(archive)],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)

    def _snapshot(self) -> tuple[tuple[str, bytes], ...]:
        # Check not just the wrapper but also the backend, ownership record and archive.
        return tuple(sorted(
            (str(path.relative_to(self.prefix)), path.read_bytes())
            for path in self.prefix.rglob("*") if path.is_file()
        ))

    def test_fresh_install_then_unapproved_npm_reinstall_requires_adoption(self) -> None:
        self.assertFalse(self.public.exists())
        self.assertEqual(setup_inventory.command_paths("opencode"), [])
        self.assertTrue(setup_managed_tools._npm_owns_public_slot(self.public))
        specs, error = parse_tool_specs(json.loads((ROOT / "config_data.json").read_text())["managed_environment"])
        self.assertIsNone(error)
        proxy = specs["proxy-tools"]
        manifest = empty_manifest()
        def managed(check):
            report = Reporter()
            setup_managed_tools.reconcile_builtin_tool(proxy, report, check=check, manifest=manifest)
            return report
        self.assertFalse(managed(False).has_conflict)
        self.assertFalse(self.public.exists(), "reserved npm public bin must not become a proxy shim")
        real_run = setup_runtime.run
        redirected = []

        def local_npm_run(cmd, *, cwd=None, env=None, timeout=None):
            args = list(map(str, cmd))
            if args[:2] == [self.npm, "view"]:
                self.assertEqual(args[2:], ["@opencode/cli", "version", "--json"])
                redirected.append("view")
                return subprocess.CompletedProcess(args, 0, '"2.4.1"\n', "")
            if args[:3] == [self.npm, "install", "-g"]:
                self.assertEqual(args[3:], ["@opencode/cli@2.4.1"])
                redirected.append("install")
                args[-1] = str(self.first)
            return real_run(args, cwd=cwd, env=env, timeout=timeout)

        reporter = Reporter()
        with patch.object(setup_runtime, "run", side_effect=local_npm_run):
            setup_runtime._reconcile_opencode_cli(
                {"dependencies": {"opencode-cli-package": "@opencode/cli"}},
                reporter, check=False, npm=self.npm,
            )
        self.assertEqual(redirected, ["view", "install"])
        self.assertTrue(any(row.component == "OpenCode CLI" and row.state == STATE_CONFIGURED
                            for row in reporter.results), reporter.results)
        candidate, argv = setup_inventory.raw_opencode_target()
        self.assertEqual(candidate, self.public.resolve())
        vendor = Path(argv[-1])
        self.assertEqual(setup_inventory.npm_opencode_version(vendor.parent), "2.4.1")
        self.assertTrue(setup_managed_tools._npm_owns_public_slot(self.public))
        self.assertNotEqual(opencode_legacy.guarded_backend(vendor), vendor)
        self.assertFalse(managed(False).has_conflict)
        self.assertNotIn("opencode", manifest["managed_tools"]["proxy-tools"]["entrypoints"])
        self.assertFalse(self.log.exists(), "fresh-install verification must not launch vendor")

        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            inherited = {**self.env, "AGENT_TOOLCHAIN_SOCKS_HOST": "127.0.0.1",
                         "AGENT_TOOLCHAIN_SOCKS_PORT": str(closed.getsockname()[1])}
            command = (["cmd", "/d", "/c", "opencode", "--version"] if os.name == "nt"
                       else ["opencode", "--version"])
            launched = subprocess.run(
                command, env=inherited, cwd=self.root,
                capture_output=True, text=True, timeout=30, shell=False,
            )
        self.assertEqual(launched.returncode, 78, launched.stderr)
        self.assertIn("SOCKS5", launched.stderr)
        self.assertFalse(self.log.exists(), "guard must block even vendor --version")

        # This is a genuine npm replacement, not a hand-edited vendor file.
        self._npm_install(self.second)
        candidate, argv = setup_inventory.raw_opencode_target()
        self.assertEqual(candidate, self.public.resolve())
        vendor = Path(argv[-1])
        self.assertEqual(setup_inventory.npm_opencode_version(vendor.parent), "2.4.2")
        reviewed_sha = hashlib.sha256(vendor.read_bytes()).hexdigest()
        before = self._snapshot()
        # Drive the public check dispatcher through the two relevant phases.
        # Stub unrelated git/network reconciliation, keep guard and inventories real.
        def managed_phase(*args, **kwargs):
            report = managed(kwargs["check"])
            self.assertTrue(any(reviewed_sha in row.detail for row in report.results))
            return 2 if report.has_conflict else 0
        def inventory_phase(_):
            setup_inventory.external_cli_inventory(setup_inventory.ExternalCliSpec("opencode"))
            setup_inventory.executable_inventory("opencode")
            return 0
        with patch.object(toolchainctl, "_managed_phase", side_effect=managed_phase), \
                patch.object(toolchainctl.setup_core, "main", side_effect=inventory_phase) as inventory_check, \
                patch.object(toolchainctl, "_reconcile_routerai_model_labels", return_value=0):
            self.assertEqual(toolchainctl.main(["check"]), 2)
            inventory_check.assert_called_once()
        self.assertFalse(self.log.exists(), "toolchainctl check started an unapproved program")
        with self.assertRaisesRegex(ValueError, "adopt opencode-backend --expected-sha " + reviewed_sha):
            opencode_legacy.reconcile_installation(vendor, check=True)
        # Inventory remains read-only: it reads package metadata rather than executing --version.
        inventory = setup_inventory.executable_inventory("opencode")
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0].version, "2.4.2")
        self.assertEqual(inventory[0].manager, "npm")
        self.assertFalse(self.log.exists())
        with self.assertRaisesRegex(ValueError, "adopt opencode-backend --expected-sha " + reviewed_sha):
            opencode_legacy.reconcile_installation(vendor, check=False)
        self.assertEqual(self._snapshot(), before, "unapproved check/apply must leave installation unchanged")
        self.assertFalse(self.log.exists())

        self.assertTrue(opencode_legacy.reconcile_installation(
            vendor, check=False, expected_sha=reviewed_sha,
        ))
        self.assertEqual(hashlib.sha256(opencode_legacy.guarded_backend(vendor).read_bytes()).hexdigest(),
                         reviewed_sha)
        self.assertFalse(opencode_legacy.reconcile_installation(vendor, check=False))
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
