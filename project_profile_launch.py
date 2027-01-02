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
    revision = revision_record(root)
    if not revision and not active(root):
        return env
    if not verified:
        raise ValueError("Профиль требует подтверждённую установку OpenCode")
    if any(a.partition("=")[0] in {"--auto", "--yolo", "--dangerously-skip-permissions"} for a in argv):
        raise ValueError("Этот режим несовместим с разрешениями доверенного проекта")
    if any(a.partition("=")[0] in {"--server", "--attach", "--remote", "--no-standalone"} for a in argv):
        raise ValueError("Профиль проекта требует отдельный локальный сервер")
    if revision:
        if (version_number(version) != "2.4.6" or platform.machine().lower() not in {"amd64", "x86_64"}
                or sys.platform not in {"win32", "linux"} or env.get("OPENCODE_CONFIG_CONTENT")):
            raise ValueError("Профиль сверки несовместим. Для отключения используйте revision-disable")
        entry = {"package": str(revision_location(root)), "options": {"root": str(root), "agent": "build"}}
        rules = [{"action": "experimental.permission.save", "resource": value, "effect": "deny"}
                 for value in ("git_revision:*", "shell:git --no-optional-locks *")]
        return {**env, "OPENCODE_CONFIG_CONTENT": json.dumps({"plugins": [entry], "policies": rules})}
    directory, _ = location(root)
    return configured_env(env, root, policy_dir(directory), version)


# Included in both the core and the immutable proxy-tools release.
REVISION_PINS = {
    "bridge.py": "306523681a3a747585030521c47aed9b9de32968e2d3f3f50886bf13ce3c3724",
    "revision_reader.py": "35832108dac96885c3e8d530e243d2d3f73dbfeb9138d751ebd3b52bd08a40c3",
    "profile.js": "cb9f1d16f3d140ba5f8acfb8328ee4df9e1a9ffaed13e0c5eff6e95eb57dee7e",
    "package.json": DIGESTS["package.json"],
    "project_git_status.py": "1bda355050ac59eb947a3895b992f2dfdd2782252a684c8b50f961a16ff168a7",
}


def revision_location(root):
    directory, path = location(root)
    return directory / ("revision-" + path.stem)


def revision_sources(root, core=None):
    from setup_lib import data_root
    core = core or data_root() / "core"
    base = core / "templates" / "git-revision-v1"
    files = {}
    for name, digest in REVISION_PINS.items():
        path = (core if name == "project_git_status.py" else base) / name
        if (_plain_stat(path).st_size > 65536 or path.resolve(strict=True) != path
                or path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
            raise ValueError("Нарушена целостность пакета сверки ревизий")
        files[name] = path
    return files


def revision_package(root, record, core=None):
    files = revision_sources(root, core)
    python = Path(sys.executable).resolve(strict=True)
    if python.is_relative_to(root) or python.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Не подтверждён интерпретатор")
    body = encoded(record)
    checks = [[str(files[k]), v] for k, v in REVISION_PINS.items()]
    checks += [[str(python), hashlib.sha256(python.read_bytes()).hexdigest()],
               [str(revision_location(root) / "activation.json"), hashlib.sha256(body).hexdigest()]]
    spec = dict(record=record, python=str(python), files=checks, bridge=str(files["bridge.py"]))
    return {"package.json": files["package.json"].read_bytes(), "profile.js": files["profile.js"].read_bytes(),
            "binding.js": b"export default " + encoded(spec), "activation.json": body}


def valid_repository(name):
    return (isinstance(name, str) and re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,62}", name)
            and not re.fullmatch("con|prn|aux|nul|com[0-9]|lpt[0-9]", name.lower()))


def revision_record(root, core=None):
    folder = revision_location(root)
    if not os.path.lexists(folder):
        return None
    state = canonical_state_dir()
    _owned_state(state, required=True)
    _outside_workspace(state, observe_workspace(str(root)))
    _plain_stat(folder.parent, directory=True)
    _plain_stat(folder, directory=True)
    path = folder / "activation.json"
    if _plain_stat(path).st_size > 16384:
        raise ValueError("Повреждена запись сверки")
    row = json.loads(path.read_bytes())
    if (not isinstance(row, dict) or set(row) != {"schema", "parent", "root", "repository", "target", "generation"}
            or row["schema"] != "revision/1" or row["root"] != str(root)
            or not valid_repository(row["repository"])
            or not isinstance(row["target"], dict) or not isinstance(row["generation"], str)
            or not re.fullmatch("[0-9a-f]{32}", row["generation"])):
        raise ValueError("Неверная запись сверки")
    target = root / row["repository"]
    observed = observe_workspace(str(target))
    from setup_workspace_trust import WorkspaceTrustProvider
    fact = WorkspaceTrustProvider().lookup(observed)
    if (active(root) or active(target) or not fact or "git_read" not in fact["scopes"]
            or row["target"].get("workspace") != observed
            or any(os.path.lexists(p / ".git") for p in (root, *root.parents))
            or any(os.path.lexists(target / f) for f in (".opencode", "opencode.json", "opencode.jsonc",
                                                          ".opencode.json", ".opencode.jsonc", "tui.json", "tui.jsonc", ".gitmodules"))):
        raise ValueError("Изменились условия сверки или отозван git_read")
    info = _plain_stat(root, directory=True)
    if row["parent"] != f"{info.st_dev}:{info.st_ino}":
        raise ValueError("Изменился каталог запуска")
    package = revision_package(root, row, core)
    if {p.name for p in folder.iterdir()} != set(package):
        raise ValueError("Изменён состав профиля сверки")
    for name, data in package.items():
        if _plain_stat(folder / name).st_size != len(data) or (folder / name).read_bytes() != data:
            raise ValueError("Изменён файл профиля сверки")
    return row
