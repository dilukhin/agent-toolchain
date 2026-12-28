"""Explicit, local-only bundles. The legacy and pinned single-file installers are separate."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat

import bootstrap_core

from setup_lib import atomic_write, sha256_bytes, unique_json_object, validate_skill
from setup_manifest import load_manifest, save_manifest

INDEX = "skills/bundles.json"
PREFIX = "builtin skill "
PENDING = "pending_builtin_skills_v1"


def _validate_paths(paths: list[str]) -> None:
    """One portable namespace for the union of desired files and retirements."""
    seen = {}
    files = set()
    for path in sorted(paths):
        parts = path.split("/")
        if len(parts) < 2 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", parts[0]):
            raise ValueError(f"Недопустимый путь навыка {path!r}")
        prefix = ""
        for part in parts:
            if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}", part)
                    or part.endswith(".") or part.lower() == "__pycache__"
                    or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", part.split(".")[0].lower())):
                raise ValueError(f"Недопустимый путь навыка {path!r}")
            prefix = f"{prefix}/{part}" if prefix else part
            if prefix in files or seen.setdefault(prefix.lower(), prefix) != prefix:
                raise ValueError(f"Совпадение путей навыка {path!r}")
        files.add(path)


def _regular(path: Path) -> bool:
    """Inspect every ancestor before reading through it, including Windows junctions."""
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            return False
        expected = stat.S_ISREG if entry == path else stat.S_ISDIR
        if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Ссылка или неподходящий тип файла {entry}")
    return True


def sources(root: Path) -> dict[str, Path]:
    """Only listed files (including the index) enter the self-describing core."""
    index = root / INDEX
    if not _regular(index):
        return {}
    data = json.loads(index.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
    if (not isinstance(data, dict) or set(data) != {"schema", "skills"}
            or type(data["schema"]) is not int or data["schema"] != 1 or not isinstance(data["skills"], dict)):
        raise ValueError("Нужен перечень встроенных навыков схемы 1")
    env = json.loads((root / "config_data.json").read_text(encoding="utf-8"),
                     object_pairs_hook=unique_json_object)["managed_environment"]
    reserved = set(env["owned_skills"]) | set(env["external_skills"]) | {"remote-long-running"}
    paths = []
    for name, members in data["skills"].items():
        if (name in reserved or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
                or not isinstance(members, list) or "SKILL.md" not in members
                or not all(isinstance(item, str) for item in members)):
            raise ValueError(f"Проверьте имя и состав встроенного навыка {name!r}")
        paths.extend(f"{name}/{item}" for item in members)
    _validate_paths(paths)
    result = {INDEX: index}
    for path in sorted(paths):
        source = root / "skills" / path
        if not _regular(source):
            raise ValueError(f"Нет файла комплекта {source}")
        name, member = path.split("/", 1)
        if member == "SKILL.md":
            valid, detail = validate_skill(source, name)
            if not valid:
                raise ValueError(f"{path}: {detail}")
        result[f"skills/{path}"] = source
    return result


@dataclass(frozen=True)
class Change:
    destination: Path
    current: str | None
    content: bytes | None
    record: dict | None
    personal: bool = False


def _digest(path: Path) -> str | None:
    return sha256_bytes(path.read_bytes()) if _regular(path) else None


def check_source(root: Path) -> bool:
    """Staging reads the source list directly. Installation requires a matching core."""
    listed = _regular(root / INDEX)
    marker_path = root / bootstrap_core.CORE_MARKER
    if not _regular(marker_path):
        if listed:
            raise ValueError("Для установки комплекта сначала подготовьте ядро через bootstrap")
        return False
    marker = json.loads(marker_path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
    payload = marker.get("payload") if isinstance(marker, dict) else None
    declared = isinstance(payload, list) and any(
        isinstance(item, dict) and item.get("path") == INDEX for item in payload
    )
    if listed != declared or (listed and not bootstrap_core._owned_core(root)):
        raise ValueError("Не подтверждён состав установленного ядра с навыками")
    return listed


def plan(root: Path, skills: Path, manifest: dict) -> dict[str, Change]:
    check_source(root)
    desired = {key.removeprefix("skills/"): path for key, path in sources(root).items() if key != INDEX}
    owned = {key[len(PREFIX):]: record for key, record in manifest["managed_files"].items()
             if key.startswith(PREFIX)}
    paths = sorted(desired.keys() | owned.keys())
    _validate_paths(paths)
    pending = manifest.get(PENDING, {})
    if not isinstance(pending, dict):
        raise ValueError("Повреждена запись о прерванной установке навыков")
    changes = {}
    for path in paths:
        name = path.split("/", 1)[0]
        if f"{name}/SKILL.md" not in desired:
            raise ValueError(f"Нет описания ранее установленного комплекта {name}")
        destination = skills / path
        label = f"opencode_setup:skills/{path}"
        previous = owned.get(path)
        if path in owned and (
                not isinstance(previous, dict) or previous.get("source") != label
                or previous.get("path") != str(destination) or not isinstance(previous.get("sha256"), str)
                or not re.fullmatch("[a-f0-9]{64}", previous["sha256"])):
            raise ValueError(f"Не подтверждена принадлежность файла {destination}")
        current = _digest(destination)
        content = desired[path].read_bytes() if path in desired else None
        target = sha256_bytes(content) if content is not None else None
        record = {"path": str(destination), "source": label, "sha256": target} if target else None
        if path not in pending:
            if previous is None and current is not None and current == target:
                continue  # Equal bytes alone never establish ownership.
            if current is not None and current != (previous or {}).get("sha256"):
                raise ValueError(f"Сохранён пользовательский или изменённый файл {destination}")
            if current == target and previous == record:
                continue
        else:
            # Resume only this release and only from a proved pre- or post-image.
            entry = pending[path]
            before = entry.get("before") if isinstance(entry, dict) else None
            expected = {"path": str(destination), "before": before, "after": target}
            created = isinstance(entry, dict) and entry.get("created") is True
            if created:
                expected["created"] = True
            if (entry != expected or before not in (None, (previous or {}).get("sha256"))
                    or current not in (before, target)
                    or (created and (before is not None or target is None or current != target))):
                raise ValueError(f"Проверьте прерванную установку файла {destination}")
            if before is None and current is not None and not created:
                # The journal proves intent only. A matching file may have appeared
                # before the write or after it but before our confirmation.
                changes[path] = Change(destination, current, content, record, personal=True)
                continue
        changes[path] = Change(destination, current, content, record)
    if PENDING in manifest and (not pending or pending.keys() != changes.keys()):
        raise ValueError("Изменился состав прерванной установки навыков")
    return changes


def publish(changes: dict[str, Change], manifest_path: Path, initial: dict, migration: bool) -> dict:
    """Journal before writing. Commit ownership only after all post-images match."""
    state = copy.deepcopy(initial)
    managed = state["managed_files"]
    if load_manifest(manifest_path) != (initial, None, migration):
        raise ValueError("Манифест изменился перед установкой навыков")
    if PENDING not in state:
        state[PENDING] = {
            path: {"path": str(change.destination), "before": change.current,
                   "after": (change.record or {}).get("sha256")}
            for path, change in changes.items()
        }
        save_manifest(manifest_path, state)
    for path, change in changes.items():
        dest = change.destination
        if _digest(dest) != change.current:
            raise ValueError(f"Файл изменился во время установки {dest}")
        if change.content is None:
            if change.current is not None:
                dest.unlink()
        elif change.current != change.record["sha256"]:
            atomic_write(dest, change.content)
            if change.current is None:
                if (_digest(dest) != change.record["sha256"]
                        or load_manifest(manifest_path) != (state, None, False)):
                    raise ValueError(f"Не подтверждено создание файла {dest}")
                state[PENDING][path]["created"] = True
                save_manifest(manifest_path, state)
    for path, change in changes.items():
        if _digest(change.destination) != state[PENDING][path]["after"]:
            raise ValueError(f"Не подтверждён результат установки {change.destination}")
    if load_manifest(manifest_path) != (state, None, False):
        raise ValueError("Манифест изменился во время установки навыков")
    del state[PENDING]
    for path, change in changes.items():
        if change.personal or change.record is None:
            managed.pop(PREFIX + path, None)
        else:
            managed[PREFIX + path] = change.record
    save_manifest(manifest_path, state)
    return state
