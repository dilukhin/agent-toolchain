"""Verify an npm V2 installation before publishing its command."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess

import opencode_legacy
import setup_inventory
from setup_lib import run


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400 if os.name == "nt" else (
            stat.S_ISREG(info.st_mode) and not path.is_symlink())
    except FileNotFoundError:
        return False


def _safe_directory(path: Path) -> None:
    if path.is_symlink() or (os.name == "nt" and _exists(path)
                             and getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
        raise ValueError(f"ссылка в пути npm global prefix: {path}")
    if path.exists() and (not path.is_dir() or (os.name != "nt" and (
            path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022))):
        raise ValueError(f"небезопасный каталог npm global prefix: {path}")


def _slots(prefix: Path) -> tuple[Path, ...]:
    if os.name == "nt":
        return tuple(prefix / name for name in ("opencode", "opencode.cmd", "opencode.ps1",
                                                "opencode2", "opencode2.cmd", "opencode2.ps1"))
    return prefix / "bin/opencode", prefix / "bin/opencode2"


def preflight(npm: str, runner=run) -> tuple[Path, Path]:
    """Resolve and vet the actual npm prefix; never rely on a PATH lookup for its bin."""
    try:
        cp = runner([npm, "prefix", "-g"], timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("истекло время проверки npm prefix; установка не начиналась") from exc
    if cp.returncode or not cp.stdout.strip() or len(cp.stdout.splitlines()) != 1:
        raise ValueError("не удалось подтвердить npm global prefix")
    prefix = Path(cp.stdout.strip()).expanduser()
    if not prefix.is_absolute() or prefix.resolve() != prefix:
        raise ValueError(f"небезопасный npm global prefix: {prefix}")
    if not prefix.is_relative_to(Path.home().resolve()):
        raise ValueError(f"npm global prefix вне домашнего каталога: {prefix}")
    parts = (prefix, prefix / "node_modules", prefix / "node_modules/@opencode") if os.name == "nt" else (
        prefix, prefix / "bin", prefix / "lib", prefix / "lib/node_modules",
        prefix / "lib/node_modules/@opencode")
    for parent in parts:
        _safe_directory(parent)
    package = (prefix / "node_modules/@opencode/cli" if os.name == "nt" else
               prefix / "lib/node_modules/@opencode/cli")
    if _exists(package) or any(_exists(slot) for slot in _slots(prefix)):
        raise ValueError("npm package или команда уже существуют; fresh-install не перезаписывает установку")
    return package, prefix / ("opencode.cmd" if os.name == "nt" else "bin/opencode")


def _metadata(path: Path) -> dict:
    if not _regular(path) or path.stat().st_size > 65536:
        raise ValueError(f"неподтверждённые метаданные npm: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"неподтверждённые метаданные npm: {path}")
    return data


def platform_source(package: Path, version: str) -> tuple[Path, Path, str]:
    """Read official layout, including the exact placeholder bytes, without running a bin."""
    machine = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower())
    system = {"linux": "linux", "darwin": "darwin", "windows": "windows"}.get(platform.system().lower())
    if not machine or not system:
        raise ValueError("неподдерживаемая платформа V2 npm")
    data = _metadata(package / "package.json")
    bins, deps, scripts = data.get("bin"), data.get("optionalDependencies"), data.get("scripts")
    if (data.get("name") != "@opencode/cli" or data.get("version") != version
             or not isinstance(bins, dict) or set(bins) != {"opencode", "opencode2"}
             or data.get("opencodeSourceBinary", "opencode") != "opencode"
            or any(not isinstance(bins.get(key), str) or
                   bins[key].removeprefix("./") != "bin/opencode.exe"
                   for key in ("opencode", "opencode2"))
            or not isinstance(deps, dict) or not isinstance(scripts, dict)
            or scripts.get("postinstall") != "node ./postinstall.mjs"):
        raise ValueError("метаданные установленного @opencode/cli не соответствуют официальному V2 layout")
    vendor = package / "bin/opencode.exe"
    if not _regular(vendor) or vendor.stat().st_size > 4096:
        raise ValueError("ожидалась заглушка официального пакета, а не исполняемый bin")
    placeholder = vendor.read_bytes()
    if (not placeholder.startswith(b'echo "Error: @opencode/cli') or
            b"postinstall script was not run." not in placeholder or
            not placeholder.rstrip().endswith(b"exit 1")):
        raise ValueError("не подтверждена заглушка @opencode/cli")
    placeholder_sha = hashlib.sha256(placeholder).hexdigest()

    names = [name for name, value in deps.items()
             if re.fullmatch(r"@opencode/cli-(linux|darwin|windows)-(x64|arm64)(?:-baseline)?(?:-musl)?", name)
             and value == version and name.startswith(f"@opencode/cli-{system}-{machine}")]
    musl = system == "linux" and Path("/etc/alpine-release").exists()
    names = [name for name in names if ("-musl" in name) == musl]
    avx2 = False
    if system == "linux":
        try:
            avx2 = "avx2" in Path("/proc/cpuinfo").read_text().lower().split()
        except OSError:
            pass
    if system == "windows" and machine == "x64":
        import ctypes
        avx2 = bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))
    if machine == "x64" and not avx2:
        names = [name for name in names if "-baseline" in name]
    names.sort(key=lambda name: "-baseline" in name)
    source_name = "opencode.exe" if system == "windows" else "opencode"
    prefix = package.parents[2] if os.name == "nt" else package.parents[3]
    private_prefix = os.name != "nt" and not prefix.stat().st_mode & 0o077
    for name in names:
        # npm hoists global optional packages alongside the CLI; local nesting is also legal.
        for root in (package / "node_modules", package.parent.parent):
            optional = root / name
            if not _regular(optional / "package.json") or optional.resolve() != optional:
                continue
            info = _metadata(optional / "package.json")
            source = optional / "bin" / source_name
            if (info.get("name") != name or info.get("version") != version
                    or not _regular(source) or source.resolve() != source
                    or (os.name != "nt" and (source.stat().st_uid != os.getuid()
                                              or source.stat().st_mode & 0o002
                                              or (source.stat().st_mode & 0o020 and not private_prefix)))):
                continue
            with source.open("rb") as stream:
                magic = stream.read(4)
            if (magic == b"\x7fELF" if system == "linux" else
                    magic[:2] == b"MZ" if system == "windows" else
                    magic in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")):
                return vendor, source, placeholder_sha
    raise ValueError("не найден подтверждённый платформенный optionalDependency той же версии")


def _verify_shims(package: Path, command: Path, vendor: Path) -> None:
    prefix = command.parent if os.name == "nt" else command.parent.parent
    if os.name == "nt":
        expected = vendor.relative_to(prefix).as_posix().lower()
        for name in ("opencode", "opencode2"):
            shim = prefix / (name + ".cmd")
            if not _regular(shim) or shim.stat().st_size > 16384:
                raise ValueError(f"npm не опубликовал ожидаемый cmd shim: {shim}")
            text = shim.read_text(encoding="utf-8-sig").replace("\\", "/").lower()
            if expected not in text:
                raise ValueError(f"npm cmd shim не указывает на подтверждённый bin: {shim}")
    else:
        for name in ("opencode", "opencode2"):
            shim = prefix / "bin" / name
            if not shim.is_symlink() or shim.resolve() != vendor.resolve():
                raise ValueError(f"npm shim не указывает на подтверждённый bin: {shim}")
    if setup_inventory.npm_opencode_version(package) is None:
        raise ValueError("метаданные npm пакета изменились после установки guard")


def materialize_and_guard(package: Path, command: Path, version: str, *,
                          npm: str | None = None, runner=run) -> Path:
    """Guard the verified source before asking npm to publish its standard shims."""
    prefix = command.parent if os.name == "nt" else command.parent.parent
    if any(_exists(slot) for slot in _slots(prefix)):
        raise ValueError("npm опубликовал bin раньше guard либо обнаружен чужой shim")
    vendor, source, placeholder_sha = platform_source(package, version)
    if setup_inventory.npm_opencode_version(package) != version:
        raise ValueError("не подтверждена версия npm пакета")
    opencode_legacy.reconcile_installation(
        vendor, check=False, packaged_source=source, expected_placeholder=placeholder_sha,
    )
    if opencode_legacy.guarded_backend(vendor) == vendor:
        raise ValueError("защита npm bin не подтверждена")
    if npm is None:
        raise ValueError("npm необходим для безопасной публикации shims")
    if any(_exists(slot) for slot in _slots(prefix)):
        raise ValueError("перед npm rebuild появились чужие shims; не перезаписываем")
    cp = runner([npm, "rebuild", "--global", "--prefix", str(prefix),
                 "--ignore-scripts", "--bin-links=true", "@opencode/cli"])
    if cp.returncode:
        raise ValueError("npm rebuild не создал shims: " + cp.stderr.strip()[-400:])
    _verify_shims(package, command, vendor)
    return vendor
