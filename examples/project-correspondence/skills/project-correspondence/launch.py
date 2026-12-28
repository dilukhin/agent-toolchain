"""Launch from a trusted installed core, never through the profile's import path."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import ModuleType

import setup_builtin_skills as bundles
from setup_manifest import load_manifest

CORE = Path(__file__).absolute().parents[2]
NAME = "project-correspondence"
FILES = {"SKILL.md", "launch.py", "client.py", "demo.py"}


def _checked_files(skills: Path, manifest_path: Path) -> dict[str, bytes] | None:
    try:
        if not bundles._regular(manifest_path):
            return None
        state, error, migration = load_manifest(manifest_path)
        if error or migration or bundles.PENDING in state:
            return None
        if not bundles.check_source(CORE):
            return None
        prefix = f"skills/{NAME}/"
        sources = {key.removeprefix(prefix): path for key, path in bundles.sources(CORE).items()
                   if key.startswith(prefix)}
        if sources.keys() != FILES:
            return None
        checked = {}
        for name, source in sources.items():
            dest = skills / NAME / name
            if not bundles._regular(dest):
                return None
            content = dest.read_bytes()
            expected = {"path": str(dest), "source": f"opencode_setup:{prefix}{name}",
                        "sha256": hashlib.sha256(content).hexdigest()}
            if (state["managed_files"].get(f"{bundles.PREFIX}{NAME}/{name}") != expected
                    or content != source.read_bytes()):
                return None
            checked[name] = content
        if load_manifest(manifest_path) != (state, None, False):
            return None
        return checked
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def load(skills: Path, manifest_path: Path) -> ModuleType | None:
    """Execute only verified snapshots. Never import a provider or a profile .pyc."""
    files = _checked_files(skills, manifest_path)
    if files is None:
        return None
    client = ModuleType("project_correspondence")
    client.demo = ModuleType("project_correspondence_demo")
    for module, name in ((client, "client.py"), (client.demo, "demo.py")):
        module.__file__ = str(skills / NAME / name)
        exec(compile(files[name], module.__file__, "exec"), module.__dict__)
    client._ready = lambda: _checked_files(skills, manifest_path) == files
    return client
