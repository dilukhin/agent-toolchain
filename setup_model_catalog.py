"""Non-authoritative OpenCode model listings. Never choose a model from this cache."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

from setup_external_updates import cache_path
from setup_lib import atomic_write, unique_json_object

_OWNER = "agent-toolchain/opencode-models"
_LIMIT = 1024 * 1024
# Numeric successors only. Keep the provider, product and family separate.
_VERSION = re.compile(r"(openai/gpt-)([0-9]{1,4}(?:\.[0-9]{1,4}){0,2})-(astra|sol|luna|terra)")
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._:@/+~-]+")


def _path() -> Path:
    return cache_path().with_name("opencode-models.json")


def _read(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("untrusted cache")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > _LIMIT:
        raise ValueError("invalid cache")
    record = json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
    if (not isinstance(record, dict) or record.get("owner") != _OWNER or record.get("schema") != 1
            or type(record.get("checked")) is not int or not 0 < record["checked"] < 4102444800):
        raise ValueError("unknown cache")
    for field in ("available", "seen"):
        values = record.get(field)
        if not isinstance(values, list) or not all(isinstance(v, str) and _VERSION.fullmatch(v) for v in values):
            raise ValueError("invalid catalog")
    if not set(record["available"]).issubset(record["seen"]):
        raise ValueError("inconsistent catalog")
    return record


@contextmanager
def checked_command():
    from proxy_tools import project_probe_environment
    from setup_inventory import guarded_opencode_target
    # OpenCode loads plugins and resolves models relative to cwd. Never use
    # a project's working tree or inline session overrides for this probe.
    with tempfile.TemporaryDirectory(prefix="toolchain-models-") as tmp, project_probe_environment() as env:
        for key in ("OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG", "OPENCODE_SERVER_URL", "OPENCODE_PASSWORD"):
            env.pop(key, None)
        _, executable = guarded_opencode_target()
        kwargs = dict(cwd=tmp, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, check=True)
        version = subprocess.run([*executable, "--version"], stdout=subprocess.PIPE,
                                 timeout=10, **kwargs).stdout.decode("ascii").strip()
        yield executable, version, kwargs


def _query():
    from proxy_tools import _guarded_args
    with checked_command() as (executable, version, kwargs):
        argv, _ = _guarded_args(["models"], version)
        with tempfile.TemporaryFile() as output:
            subprocess.run([*executable, *argv], stdout=output, timeout=30, **kwargs)
            output.seek(0)
            raw = output.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("large response")
    lines = [line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()]
    if not lines or any(len(line) > 500 or not _IDENTIFIER.fullmatch(line) for line in lines):
        raise ValueError("unknown model list")
    return set(lines)


def _versions(values):
    result = {}
    for value in values:
        match = _VERSION.fullmatch(value.split("#", 1)[0])
        if match:
            numbers = tuple(map(int, match[2].split(".")))
            major = numbers + (0,) * (3 - len(numbers))
            key = (match[1], match[3])
            result[key] = max(result.get(key, ((), "")), (major, match[0]))
    return result


def _newer(listed, reference):
    baseline = _versions(reference)
    return sorted(item for key, (version, item) in _versions(listed).items()
                  if key in baseline and version > baseline[key][0])


def refresh_models(routes):
    """Report each numeric successor once. Failures are non-blocking."""
    try:
        path = _path()
        old = _read(path)
        available = {m for m in _query() if _VERSION.fullmatch(m)}
        if not available:
            raise ValueError("no relevant entries")
        seen = set(old["seen"]) if old else set()
        news = _newer(available, set(routes.values()) | seen)
        record = {"owner": _OWNER, "schema": 1, "checked": int(time.time()),
                  "available": sorted(available), "seen": sorted(seen | available)}
        payload = json.dumps(record, sort_keys=True).encode()
        if len(payload) > _LIMIT or _read(path) != old:
            raise ValueError("cache changed")
        atomic_write(path, payload)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        print("Не удалось обновить список моделей OpenCode. Прежние данные сохранены.")
        return
    if news:
        print("В каталоге OpenCode найдены новые версии — " + ", ".join(news))
        print("Посмотреть назначения — toolchainctl models. Спросить совета — toolchainctl models advise")


def show_models(routes):
    try:
        record = _read(_path())
    except (OSError, ValueError, RecursionError):
        print("Проверьте локальный список моделей OpenCode.")
        return
    if record is None:
        print("Проверить каталог — toolchainctl updates refresh")
        return
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(record["checked"]))
    print(f"Каталог OpenCode на {stamp}. Доступ по подписке и цены не проверялись.")
    candidates = _newer(record["available"], routes.values())
    if candidates:
        print("Новее рекомендаций — " + ", ".join(candidates))
