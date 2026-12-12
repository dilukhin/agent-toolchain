"""Resolve a previously enabled OpenCode project profile for the managed launcher."""
from __future__ import annotations

import hashlib
import json
import os
import platform
from pathlib import Path
import re
import sys

from toolchain_state import canonical_state_dir
from setup_workspace_trust import _outside_workspace, _owned_state, _plain_stat, observe_workspace

PROFILE = "agent-toolchain.trusted-project-v2"
VERSIONS = {"2.4.2", "2.4.6"}
DIGESTS = {
    "package.json": "6142885bd53a93e70c4947d5e54cb4a405b9942dbdd3e956e669a3027dee5d44",
    "profile.js": "accc81ec10908bd4512f97c62e127c0dc43b61cb608a342fd9c4e432c7a2c76b",
}


def version_number(output):
    match = re.fullmatch(r"(?:opencode\s+)?v?(2\.\d+\.\d+)", output or "")
    return match.group(1) if match else None


def location(root):
    root = Path(root).resolve(strict=True)
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()
    directory = canonical_state_dir() / "opencode-project-v2"
    return directory, directory / (key + ".json")


def receipt(root):
    return {"schema": 1, "profile": PROFILE, "agent": "build", "workspace": observe_workspace(str(root)),
            "package": DIGESTS}


def encoded(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode()


def policy_dir(directory):
    return directory / ("policy-" + DIGESTS["profile.js"])


def verify_package(directory):
    _plain_stat(directory, directory=True)
    if {p.name for p in directory.iterdir()} != set(DIGESTS):
        raise ValueError(f"Изменён состав пакета профиля: {directory}")
    for name, digest in DIGESTS.items():
        path = directory / name
        info = _plain_stat(path)
        if info.st_size > 65536 or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Изменён файл профиля: {path}")


def active(root):
    directory, path = location(root)
    if not os.path.lexists(directory):
        return False
    _plain_stat(directory.parent, directory=True)
    _plain_stat(directory, directory=True)
    if not os.path.lexists(path):
        return False
    _owned_state(directory.parent, required=True)
    _outside_workspace(directory.parent, observe_workspace(str(root)))
    info = _plain_stat(path)
    if info.st_size > 65536 or path.read_bytes() != encoded(receipt(root)):
        raise ValueError(f"Запись включения изменилась: {path}")
    verify_package(policy_dir(directory))
    return True


def configured_env(env, root, package, version, *, preview=False):
    if (sys.platform not in {"win32", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"}
            or version_number(version) not in VERSIONS):
        raise ValueError("Для этой версии или платформы профиль OpenCode не проверен")
    if env.get("OPENCODE_CONFIG_CONTENT"):
        raise ValueError("Для профиля требуется свободный OPENCODE_CONFIG_CONTENT")
    verify_package(package)
    entry = {"package": str(package), "options": {"root": str(root), "agent": "build", "preview": preview}}
    return {**env, "OPENCODE_CONFIG_CONTENT": json.dumps({"plugins": [entry]})}


def for_launch(env, argv, version, *, verified):
    # A new server uses its initial project. The plugin also checks the actual
    # OpenCode Location, so a resumed session in another project gets no grants.
    if not os.path.lexists(canonical_state_dir() / "opencode-project-v2"):
        return env
    options = [a for a in argv if a not in {"--standalone", "--standalone=true"}]
    root = Path.cwd()
    commands = {"api", "auth", "login", "mini", "models", "run", "session", "stats"}
    if options and options[0] not in commands and not options[0].startswith("-") and Path(options[0]).is_dir():
        root = Path(options[0])
    root = root.resolve(strict=True)
    if not active(root):
        return env
    if not verified:
        raise ValueError("Профиль требует подтверждённую установку OpenCode")
    if any(a.partition("=")[0] in {"--auto", "--yolo", "--dangerously-skip-permissions"} for a in argv):
        raise ValueError("Этот режим несовместим с разрешениями доверенного проекта")
    if any(a.partition("=")[0] in {"--server", "--attach", "--remote", "--no-standalone"} for a in argv):
        raise ValueError("Профиль проекта требует отдельный локальный сервер")
    directory, _ = location(root)
    return configured_env(env, root, policy_dir(directory), version)
