"""Verify an npm V2 installation before publishing its command."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import tempfile

import opencode_legacy
import setup_inventory
from setup_lib import (Reporter, STATE_CONFIGURED, STATE_CONFLICT, STATE_FAILED, STATE_INFO,
                       STATE_MISSING, STATE_OK, run)


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
    except FileNotFoundError:
        return False


def _safe_directory(path: Path, *, private_parent: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"нужен каталог без ссылок в npm global prefix: {path}")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & (0o002 if private_parent else 0o022)):
        raise ValueError(f"небезопасный каталог npm global prefix: {path}")


def _slots(prefix: Path) -> tuple[Path, ...]:
    if os.name == "nt":
        return tuple(prefix / name for name in ("opencode", "opencode.cmd", "opencode.ps1",
                                                "opencode2", "opencode2.cmd", "opencode2.ps1"))
    return prefix / "bin/opencode", prefix / "bin/opencode2"


@dataclass(frozen=True)
class Layout:
    prefix: Path

    @property
    def package(self) -> Path:
        base = self.prefix if os.name == "nt" else self.prefix / "lib"
        return base / "node_modules/@opencode/cli"

    @property
    def vendor(self) -> Path:
        return self.package / "bin/opencode.exe"

    @property
    def command(self) -> Path:
        return self.prefix / ("opencode.cmd" if os.name == "nt" else "bin/opencode")

    @property
    def store(self) -> Path:
        # Same durable per-prefix store as the backend receipt (outside the npm tree).
        return self.package.parents[2] / ".agent-toolchain-opencode"

    @property
    def intent(self) -> Path:
        return self.store / "fresh-install.json"

    @property
    def receipt(self) -> Path:
        return self.store / "install.json"

    def validate(self) -> None:
        if not self.prefix.is_absolute() or self.prefix.resolve() != self.prefix:
            raise ValueError(f"небезопасный npm global prefix: {self.prefix}")
        if not self.prefix.is_relative_to(Path.home().resolve()):
            raise ValueError(f"npm global prefix вне домашнего каталога: {self.prefix}")
        _safe_directory(self.prefix)
        private_prefix = self.prefix.is_dir() and not self.prefix.stat().st_mode & 0o077
        _safe_directory(self.store)
        for parent in (self.command.parent, self.store.parent,
                       self.package.parent.parent, self.package.parent):
            _safe_directory(parent, private_parent=private_prefix)
        if _exists(self.package.parent.parent / "opencode-ai"):
            raise ValueError("в выбранном npm prefix уже установлен opencode-ai")


def locate(npm: str, runner=run) -> Layout:
    """Resolve and vet the actual npm prefix; never rely on a PATH lookup for its bin."""
    try:
        cp = runner([npm, "prefix", "-g"], timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("истекло время проверки npm prefix; установка не начиналась") from exc
    if cp.returncode or not cp.stdout.strip() or len(cp.stdout.splitlines()) != 1:
        raise ValueError("не удалось подтвердить npm global prefix")
    layout = Layout(Path(cp.stdout.strip()).expanduser())
    layout.validate()
    return layout


def _metadata(path: Path) -> dict:
    if not _regular(path) or path.stat().st_size > 65536:
        raise ValueError(f"неподтверждённые метаданные npm: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"неподтверждённые метаданные npm: {path}")
    return data


class MissingPlatformDependency(ValueError):
    """Verified placeholder and declaration; the selected optional package is absent."""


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
    invalid = False
    for name in names:
        # npm hoists global optional packages alongside the CLI; local nesting is also legal.
        for root in (package / "node_modules", package.parent.parent):
            optional = root / name
            if optional.resolve() != optional:
                invalid = True
                continue
            manifest = optional / "package.json"
            if not _exists(manifest):
                continue
            if not _regular(manifest):
                invalid = True
                continue
            info = _metadata(manifest)
            source = optional / "bin" / source_name
            if info.get("name") != name or info.get("version") != version:
                invalid = True
                continue
            if not _exists(source):
                continue
            if (not _regular(source) or source.resolve() != source
                    or (os.name != "nt" and (source.stat().st_uid != os.getuid()
                                              or source.stat().st_mode & 0o002
                                              or (source.stat().st_mode & 0o020 and not private_prefix)))):
                invalid = True
                continue
            with source.open("rb") as stream:
                magic = stream.read(4)
            if (magic == b"\x7fELF" if system == "linux" else
                    magic[:2] == b"MZ" if system == "windows" else
                    magic in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")):
                return vendor, source, placeholder_sha
            invalid = True
    if names and not invalid:
        raise MissingPlatformDependency("не установлен платформенный optionalDependency той же версии")
    raise ValueError("не подтверждён платформенный optionalDependency той же версии")


def _verify_shims(layout: Layout) -> None:
    for shim in _slots(layout.prefix):
        if os.name == "nt":
            expected = layout.vendor.relative_to(layout.prefix).as_posix().lower()
            if not _regular(shim) or shim.stat().st_size > 16384:
                raise ValueError(f"не подтверждён npm shim: {shim}")
            text = shim.read_text(encoding="utf-8-sig").replace("\\", "/").lower()
            if expected not in text:
                raise ValueError(f"npm shim не указывает на подтверждённый bin: {shim}")
        elif not shim.is_symlink() or shim.resolve(strict=True) != layout.vendor:
            raise ValueError(f"npm shim не указывает на подтверждённый bin: {shim}")


def _publish_shims(layout: Layout, npm: str, version: str, runner) -> None:
    """Only add missing links; even a stopped rebuild must not clobber another command."""
    layout.command.parent.mkdir(exist_ok=True)
    if os.name != "nt":
        for shim in _slots(layout.prefix):
            try:
                shim.symlink_to(os.path.relpath(layout.vendor, shim.parent))
            except FileExistsError:
                if not shim.is_symlink() or shim.resolve() != layout.vendor:
                    raise ValueError(f"чужой npm shim сохранён: {shim}")
        return
    # Let the installed npm generate its own relative cmd/PowerShell/sh launchers.
    # It never writes to the live slots. The PE guard has no interpreter shebang.
    with tempfile.TemporaryDirectory(dir=layout.store) as tmp:
        staged = Layout(Path(tmp))
        staged.vendor.parent.mkdir(parents=True)
        staged.vendor.write_bytes(b"MZ")
        (staged.package / "package.json").write_text(json.dumps({
            "name": "@opencode/cli", "version": version,
            "bin": dict.fromkeys(("opencode", "opencode2"), "bin/opencode.exe"),
        }), encoding="utf-8")
        cp = runner([npm, "rebuild", "--global", "--prefix", tmp, "--ignore-scripts", "--bin-links=true", "@opencode/cli"])
        if cp.returncode:
            raise ValueError(f"npm rebuild не создал shims (код {cp.returncode})")
        _verify_shims(staged)
        for src, dst in zip(_slots(staged.prefix), _slots(layout.prefix)):
            try:
                os.link(src, dst)
            except FileExistsError:
                if not _regular(dst) or dst.stat().st_size != src.stat().st_size or dst.read_bytes() != src.read_bytes():
                    raise ValueError(f"чужой npm shim сохранён: {dst}")


def _package_version(layout: Layout) -> str:
    if layout.package.resolve() != layout.package or layout.vendor.resolve() != layout.vendor:
        raise ValueError(f"ссылка вместо ожидаемого npm package/bin: {layout.package}")
    declared = setup_inventory.npm_opencode_bin(layout.package)
    if not declared or declared[0] != layout.vendor:
        raise ValueError(f"не подтверждены метаданные npm и путь bin: {layout.package}")
    return declared[1]


def reconcile_recorded(layout: Layout, *, check: bool, registered: str | None = None) -> tuple[str, bool]:
    """Verify an existing installation without PATH discovery or an executable probe."""
    version = _package_version(layout)
    if not _exists(layout.receipt) or not opencode_legacy._record(layout.vendor):
        raise ValueError(f"нет подтверждённой записи защиты для {layout.vendor}")
    if registered is not None and version != registered:
        raise ValueError(f"npm зарегистрировал {registered}, версия пакета — {version}")
    _verify_shims(layout)
    if os.name != "nt" and not os.access(layout.vendor, os.X_OK):
        raise ValueError(f"bin не исполняется: {layout.vendor}; проверьте права и параметры монтирования")
    changed = opencode_legacy.reconcile_installation(layout.vendor, check=check)
    return version, changed


def _intent_data(layout: Layout, version: str) -> dict:
    if not isinstance(version, str) or not re.fullmatch(
            r"2\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version, re.ASCII):
        raise ValueError("для установки нужна точная версия @opencode/cli V2")
    return {"schema": 1, "prefix": str(layout.prefix), "package": "@opencode/cli", "version": version}


def _pending(layout: Layout) -> str | None:
    if not _exists(layout.intent):
        return None
    data = _metadata(layout.intent)
    if data != _intent_data(layout, data.get("version")):
        raise ValueError(f"запись начатой установки не соответствует npm prefix: {layout.intent}")
    return data["version"]


def pending_for_candidate(path: Path) -> bool:
    # A stop after publication can already have made the command visible in PATH.
    if os.name == "nt":
        layout = Layout(path.parent)
    elif path.parts[-6:] == ("lib", "node_modules", "@opencode", "cli", "bin", "opencode.exe"):
        layout = Layout(path.parents[5])
    else:
        return False
    return path in (layout.command, layout.vendor) and _exists(layout.intent)


def _require_empty(layout: Layout) -> None:
    if (_exists(layout.package) or any(_exists(slot) for slot in _slots(layout.prefix))
            or _exists(layout.receipt) or any(layout.store.glob("sha256-*"))):
        raise ValueError(f"npm package, shim или запись защиты уже существуют в {layout.prefix}; "
                         "без подтверждения начатой установки файлы не перезаписываются")


def _install_unlinked(npm: str, layout: Layout, version: str, runner) -> None:
    cp = runner([npm, "install", "-g", "--prefix", str(layout.prefix), "--ignore-scripts",
                 "--bin-links=false", "--include=optional", f"@opencode/cli@{version}"])
    if cp.returncode:
        raise ValueError(f"npm install @opencode/cli@{version}: код {cp.returncode}")


def _release_files(staged: Layout, live: Layout, version: str) -> tuple[set[Path], dict[Path, Path]]:
    """Map the reference tree to its installed locations, including npm's hoisted optionals."""
    roots = {staged.package: live.package}
    dirs: set[Path] = set()
    files: dict[Path, Path] = {}
    for name, pin in _metadata(staged.package / "package.json")["optionalDependencies"].items():
        if pin != version or not re.fullmatch(r"@opencode/cli-[a-z0-9-]+", name):
            continue
        nested = Path("node_modules") / name
        ref = staged.package / nested
        if not _exists(ref):
            ref = staged.package.parent.parent / name
            if not _exists(ref):
                continue
        dest, shared = live.package / nested, live.package.parent.parent / name
        if not _exists(dest) and _exists(shared):
            dest = shared
        else:
            dirs.update((dest.parent, dest.parent.parent))
        roots[ref] = dest

    def visit(src: Path, dst: Path) -> None:
        dst = roots.get(src, dst)
        if src.resolve() != src:
            raise ValueError(f"неожиданная ссылка в закреплённом релизе: {src}")
        if src.is_dir():
            dirs.add(dst)
            for entry in src.iterdir():
                visit(entry, dst / entry.name)
        elif _regular(src):
            files[dst] = src
        else:
            raise ValueError(f"неподдерживаемая запись npm: {src}")

    visit(staged.package, live.package)
    for ref, dest in roots.items():
        if not ref.is_relative_to(staged.package):
            visit(ref, dest)
    return dirs, files


def _verify_and_restore_unrecorded(layout: Layout, npm: str, version: str, runner) -> tuple[str, str]:
    # An intent proves the prefix/version, not the contents left by the last
    # process. Obtain an independent, scriptless npm extraction even if all the
    # usual bin headers/metadata still look valid.
    with tempfile.TemporaryDirectory(dir=layout.store) as tmp:
        staged = Layout(Path(tmp))
        _install_unlinked(npm, staged, version, runner)
        placeholder, payload, placeholder_sha = platform_source(staged.package, version)
        if not _regular(staged.package / "postinstall.mjs"):
            raise ValueError(f"неполная эталонная копия @opencode/cli@{version}: отсутствует postinstall.mjs")
        payload_sha = opencode_legacy._digest(payload)  # pin before linking any missing file
        pinned = {placeholder: placeholder_sha, payload: payload_sha}
        private = not layout.prefix.stat().st_mode & 0o077
        layout.validate()
        dirs, files = _release_files(staged, layout, version)
        missing_dirs, missing_files = [], []
        for directory in sorted(dirs, key=lambda p: len(p.parts)):
            _safe_directory(directory, private_parent=private)
            if not directory.exists():
                missing_dirs.append(directory)
            elif any(p not in dirs and p not in files for p in directory.iterdir()):
                raise ValueError(f"посторонние файлы в прерванной установке {directory}; файлы сохранены")
        for dst, src in files.items():
            if not _exists(dst):
                missing_files.append(dst)
            elif (not _regular(dst) or src.stat().st_size != dst.stat().st_size
                  or (pinned.get(src) or opencode_legacy._digest(src)) != opencode_legacy._digest(dst)):
                raise ValueError(f"файл не совпадает с закреплённым релизом: {dst}; файл сохранён")

        # Validate everything before filling even one hole. Never repair shared
        # package trees or replace a file which arrived since validation.
        for dst in (*missing_dirs, *missing_files):
            if not dst.is_relative_to(layout.package):
                raise ValueError(f"неполная общая зависимость npm: {dst}; файлы сохранены")
        _validate_snapshot(layout, version)
        for dst in (*missing_dirs, *missing_files):
            if dst.parent.resolve(strict=True) != dst.parent:
                raise ValueError(f"каталог npm изменился во время проверки: {dst.parent}")
            if dst in dirs:
                dst.mkdir(mode=0o755)
            else:
                os.link(files[dst], dst)
        return placeholder_sha, payload_sha


def _validate_snapshot(layout: Layout, version: str) -> None:
    if layout.package.resolve() != layout.package or layout.vendor.resolve() != layout.vendor:
        raise ValueError(f"неподтверждённый физический путь установки: {layout.package}")
    if not _exists(layout.package):
        _require_empty(layout)
    elif _exists(layout.package / "package.json"):
        metadata = _metadata(layout.package / "package.json")
        if (metadata.get("name"), metadata.get("version")) != ("@opencode/cli", version):
            raise ValueError(f"метаданные не совпадают с записью начатой установки @opencode/cli@{version}")
    if not _exists(layout.receipt) and any(_exists(slot) for slot in _slots(layout.prefix)):
        raise ValueError("до установки guard появились npm shims; файлы сохранены")


def _complete(layout: Layout, npm: str, version: str, retry: bool, runner) -> None:
    if not retry or not _exists(layout.package):
        _require_empty(layout)
        # npm creates these with the process umask; keep newly created prefix
        # ancestors suitable for the same ownership checks on the next apply.
        for directory in (layout.command.parent, layout.package.parent.parent, layout.package.parent):
            directory.mkdir(mode=0o755, exist_ok=True)
        if not retry:
            _install_unlinked(npm, layout, version, runner)
    layout.validate()
    _validate_snapshot(layout, version)
    if _exists(layout.receipt):
        # This includes a stop inside guard publication. Its own journal verifies
        # the backend, guard, placeholder and any interrupted file exchange.
        if _package_version(layout) != version:
            raise ValueError(f"версия npm не совпадает с записью начатой установки {version}")
        opencode_legacy.reconcile_installation(layout.vendor, check=False)
    else:
        expected_placeholder = expected_payload_sha = None
        if retry:
            expected_placeholder, expected_payload_sha = _verify_and_restore_unrecorded(layout, npm, version, runner)
            _validate_snapshot(layout, version)
        if not _exists(layout.vendor) or not _exists(layout.package / "package.json"):
            raise FileNotFoundError(f"npm не завершил запись package.json и bin: {layout.package}")
        vendor, source, digest = platform_source(layout.package, version)
        opencode_legacy.reconcile_installation(vendor, check=False, packaged_source=source,
                                               expected_placeholder=expected_placeholder or digest,
                                               expected_payload_sha=expected_payload_sha)
    if opencode_legacy.guarded_backend(layout.vendor) == layout.vendor:
        raise ValueError("защита npm bin не подтверждена")
    _publish_shims(layout, npm, version, runner)
    reconcile_recorded(layout, check=True, registered=version)
    if _pending(layout) != version:
        raise ValueError("установка изменилась во время публикации команд")
    layout.intent.unlink()


def reconcile_cli(npm: str, reporter: Reporter, *, check: bool, registered: str | None,
                  latest, runner=run, active: Path | None = None) -> str | None:
    """First install, an exact-prefix retry, or verification of a guarded off-PATH CLI."""
    state = STATE_CONFLICT
    try:
        layout = locate(npm, runner)
        pending = _pending(layout)
        if active and (not pending or active not in (layout.command, layout.vendor)):
            raise ValueError("активная команда не соответствует начатой установке в выбранном npm prefix")
        if registered and pending and registered != pending:
            raise ValueError(f"npm зарегистрировал {registered}, начатая установка — {pending}; файлы сохранены")
        if pending or (not registered and not _exists(layout.receipt)):
            version = pending
            if not version:
                _require_empty(layout)
                version = latest()
                if version is None:
                    raise ValueError("не удалось получить актуальную версию npm-пакета @opencode/cli")
            data = _intent_data(layout, version)
            if check:
                _validate_snapshot(layout, version)
                detail = "начата установка; повторите apply" if pending else "OpenCode не найден; обычный apply установит через npm"
                reporter.add("OpenCode CLI", STATE_MISSING, f"{detail}: @opencode/cli@{version} в {layout.prefix}")
                return None
            layout.prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
            layout.store.parent.mkdir(mode=0o755, exist_ok=True)
            layout.store.mkdir(mode=0o700, exist_ok=True)
            with opencode_legacy.writer_lock_file(layout.store / "fresh-install.lock"):
                layout.validate()
                if _pending(layout) != pending:
                    raise ValueError("запись установки изменилась; повторите check")
                if pending is None:
                    _require_empty(layout)
                    with tempfile.TemporaryDirectory(dir=layout.store) as tmp:
                        staged = Path(tmp) / "intent"
                        staged.write_text(json.dumps(data), encoding="utf-8")
                        os.link(staged, layout.intent)
                state = STATE_FAILED
                _complete(layout, npm, version, pending is not None, runner)
            status = STATE_CONFIGURED
        else:
            if not _exists(layout.receipt):
                raise ValueError(f"npm зарегистрировал OpenCode, но в {layout.prefix} нет записи защиты; "
                                 "проверьте PATH и владельца установки")
            version, changed = reconcile_recorded(layout, check=check, registered=registered)
            status = STATE_CONFIGURED if changed else STATE_OK
        visible = setup_inventory.command_paths("opencode")
        if not visible:
            reporter.add("OpenCode PATH", STATE_INFO, f"npm bin отсутствует в PATH этой оболочки; "
                         f"защищённую команду можно вызвать по пути {layout.command}")
            off_path_version = version
        else:
            if visible != [layout.command.resolve()]:
                raise ValueError(f"установка {layout.command} не является единственной командой в PATH")
            off_path_version = None
        reporter.add("OpenCode CLI", status, f"@opencode/cli@{version}; {layout.command}; bin защищён: {layout.vendor}")
        return off_path_version
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        retry_hint = "; устраните причину и повторите toolchainctl apply" if state == STATE_FAILED else ""
        reporter.add("OpenCode CLI", state, f"{exc}{retry_hint}")
        return None
