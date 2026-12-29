"""Read-only inventory of executable instances and duplicate-installation reporting."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from setup_lib import Reporter, STATE_INFO, data_root, public_bin_dir, run


@dataclass(frozen=True)
class ExecutableInstance:
    path: Path
    version: str | None
    manager: str
    active: bool


@dataclass(frozen=True)
class ExternalCliSpec:
    command: str
    display_name: str | None = None
    package_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExternalCliInstance:
    path: Path
    canonical_path: Path
    version: str | None
    provider: str
    provider_evidence: str
    package: str | None
    scope: str
    active: bool


@dataclass(frozen=True)
class ExternalCliInventory:
    spec: ExternalCliSpec
    instances: tuple[ExternalCliInstance, ...]
    active: ExternalCliInstance | None
    conflict: bool
    update_advice: str | None


def _windows_names(command: str) -> list[str]:
    if Path(command).suffix:
        return [command]
    pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
    names: list[str] = []
    for ext in pathext:
        if not ext:
            continue
        names.append(command + ext.lower())
        names.append(command + ext.upper())
    return names


def _proxy_entrypoint(path: Path) -> bool:
    # Исключить собственные команды до любых проверок --version, включая check.
    if path.name in {"opencode.py", "opencode-proxied.py"}:
        return path.parent.parent == data_root() / "tools/proxy-tools/releases"
    if os.name == "nt" and path.parent == public_bin_dir() and path.suffix.lower() == ".exe":
        # Только фильтр инвентаризации, не доказательство владения при обновлении.
        with path.open("rb") as stream:
            return b"# agent-toolchain:windows-console:v1\n" in stream.read(1024 * 1024)
    if os.name == "nt" and path.parent == public_bin_dir() and path.suffix.lower() == ".cmd":
        with path.open("rb") as stream:
            return stream.readline(100).removeprefix(b"\xef\xbb\xbf").rstrip() == (
                b"@REM agent-toolchain:managed-entrypoint:v1:proxy-tools"
            )
    return False


def command_paths(command: str) -> list[Path]:
    """Return all physical command candidates in PATH order without changing PATH."""
    names = _windows_names(command) if os.name == "nt" else [command]
    found: list[Path] = []
    seen: set[str] = set()
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_dir:
            continue
        directory = Path(raw_dir.strip('"')).expanduser()
        for name in names:
            candidate = directory / name
            try:
                if not candidate.is_file():
                    continue
                resolved = candidate.resolve()
                if command == "opencode" and _proxy_entrypoint(resolved):
                    continue
            except OSError:
                continue
            key = os.path.normcase(str(resolved))
            if key in seen:
                continue
            if os.name != "nt" and not os.access(resolved, os.X_OK):
                continue
            seen.add(key)
            found.append(resolved)
    return found


class OpenCodeNotInstalled(FileNotFoundError):
    """No external OpenCode command was found on PATH."""


def raw_opencode_target() -> tuple[Path, list[str]]:
    """Resolve the installed program without executing PATH launchers or probing versions."""
    from opencode_legacy import native_entrypoint
    candidates = command_paths("opencode")
    if not candidates:
        raise OpenCodeNotInstalled("внешняя программа OpenCode не найдена в PATH")
    if len(candidates) != 1:
        raise ValueError(f"ожидалась одна внешняя установка OpenCode, найдено {len(candidates)}")
    path = candidates[0]
    native = native_entrypoint()
    if path == native.resolve():
        if native.is_symlink():
            raise ValueError(f"не подтверждена ссылка вместо native executable: {native}")
        return path, [str(path)]

    # npm's Windows shim and POSIX symlink must refer to the bin declared by
    # the installed package. The published bin can be native, including .exe.
    if os.name == "nt" and path.suffix.lower() == ".cmd":
        packages = [path.parent / "node_modules" / name for name in ("@opencode/cli", "opencode-ai")]
    else:
        packages = [p for p in path.parents if p.parts[-3:] == ("node_modules", "@opencode", "cli")
                    or p.parts[-2:] == ("node_modules", "opencode-ai")]
    matches = []
    for package in packages:
        result = _npm_package_bin(package)
        if result is None:
            continue
        if os.name == "nt" and path.suffix.lower() == ".cmd":
            target = result[0]
            try:
                with path.open("rb") as stream:
                    shim = stream.read(16384).decode("utf-8-sig").replace("\\", "/").lower()
                if target.relative_to(path.parent.resolve()).as_posix().lower() in shim:
                    matches.append((package, result))
            except (OSError, ValueError):
                pass
        elif result[0] == path:
            matches.append((package, result))
    if len(matches) != 1:
        raise ValueError(f"не удалось подтвердить установку OpenCode: {path}")
    package, (target, _) = matches[0]
    if os.name == "nt" and package.name == "opencode-ai" and not target.suffix:
        # V1's declared bin is an extensionless Node script on Windows.
        with target.open("rb") as stream:
            if stream.readline(128).rstrip() != b"#!/usr/bin/env node":
                raise ValueError(f"не подтверждён Node launcher OpenCode 1: {target}")
        nodes = command_paths("node.exe")
        if not nodes:
            raise ValueError("не найден node.exe")
        return path, [str(nodes[0]), str(target)]
    return path, opencode_backend_argv(target)


def opencode_backend_argv(target: Path) -> list[str]:
    if os.name == "nt" and target.suffix.lower() in {".js", ".cjs", ".mjs"}:
        nodes = command_paths("node.exe")
        if not nodes:
            raise ValueError("не найден node.exe для запуска OpenCode")
        return [str(nodes[0]), str(target)]
    if os.name == "nt" and target.suffix.lower() != ".exe":
        raise ValueError("неизвестный формат исполняемого файла OpenCode")
    return [str(target)]


def _npm_package_bin(vendor: Path) -> tuple[Path, str] | None:
    """Verify an npm V1/V2 bin from a bounded metadata snapshot, without execution."""
    try:
        name = ("@opencode/cli" if vendor.name == "cli" and vendor.parent.name == "@opencode"
                else "opencode-ai" if vendor.name == "opencode-ai" and vendor.parent.name == "node_modules"
                else None)
        if name is None or vendor.is_symlink():
            return None
        metadata = vendor / "package.json"
        if not stat.S_ISREG(metadata.lstat().st_mode) or metadata.stat().st_size > 65536:
            return None
        data = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("name") != name:
            return None
        bins = data.get("bin")
        relative = bins.get("opencode") if isinstance(bins, dict) else None
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            return None
        binary = vendor / relative
        if not stat.S_ISREG(binary.lstat().st_mode) or not binary.resolve(strict=True).is_relative_to(vendor.resolve()):
            return None
        version = data.get("version")
        if not isinstance(version, str) or not re.fullmatch(
            rf"{'2' if name == '@opencode/cli' else '1'}\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version
        ):
            return None
        return binary.resolve(), version
    except (OSError, ValueError):
        return None

def npm_opencode_bin(vendor: Path) -> tuple[Path, str] | None:
    return _npm_package_bin(vendor) if vendor.parts[-2:] == ("@opencode", "cli") else None


def npm_opencode_version(package: Path) -> str | None:
    result = npm_opencode_bin(package)
    return result[1] if result else None


def _opencode_metadata_version(path: Path) -> str | None:
    from opencode_legacy import native_entrypoint, native_version
    if path == native_entrypoint():
        try:
            return native_version(path)
        except (OSError, ValueError):
            return None
    if os.name == "nt" and path.suffix.lower() == ".cmd":
        try:
            return _npm_version_for_path(path)
        except ValueError:
            pass
        return None
    vendor = next((p for p in path.parents if p.parts[-3:] == ("node_modules", "@opencode", "cli")
                   or p.parts[-2:] == ("node_modules", "opencode-ai")), None)
    if vendor is None:
        return None
    result = _npm_package_bin(vendor)
    return result[1] if result and result[0] == path else None


def _npm_version_for_path(path: Path) -> str:
    # The same verifier as launch; a neighbouring package alone is not evidence.
    candidates = [path.parent / "node_modules" / name for name in ("@opencode/cli", "opencode-ai")]
    versions = []
    for package in candidates:
        result = _npm_package_bin(package)
        if result:
            target, version = result
            try:
                with path.open("rb") as stream:
                    shim = stream.read(16384).decode("utf-8-sig").replace("\\", "/").lower()
                if target.relative_to(path.parent.resolve()).as_posix().lower() in shim:
                    versions.append(version)
            except (OSError, ValueError):
                pass
    if len(versions) != 1:
        raise ValueError(f"не удалось подтвердить npm shim: {path}")
    return versions[0]


def _guarded_backend_for(target: Path) -> Path:
    from opencode_legacy import guarded_backend, native_entrypoint
    if target == native_entrypoint() or target.is_relative_to(Path.home().resolve()):
        return guarded_backend(target)
    # A shared/system npm installation is read-only. Do not let the HOME-only
    # ownership store reject a clean external bin, or bypass a damaged record.
    package = next((p for p in target.parents if p.parts[-3:] == ("node_modules", "@opencode", "cli")
                    or p.parts[-2:] == ("node_modules", "opencode-ai")), None)
    declared = _npm_package_bin(package) if package else None
    if not declared or declared[0] != target:
        raise ValueError(f"не подтверждён npm bin вне HOME: {target}")
    artifacts = [target.with_name(".agent-toolchain-" + target.name + ".json"),
                 target.with_name(".agent-toolchain-backend-" + target.name)]
    if package.name == "cli":
        artifacts.append(package.parents[2] / ".agent-toolchain-opencode")
    if any(os.path.lexists(p) for p in artifacts) or any(target.parent.glob(".agent-toolchain-*" + target.name)):
        raise ValueError(f"не подтверждена managed-запись OpenCode вне HOME: {target}")
    return target


def guarded_opencode_target(*, allow_v1: bool = False) -> tuple[Path, list[str]]:
    candidate, argv = raw_opencode_target()
    if not allow_v1 and any(p.parts[-2:] == ("node_modules", "opencode-ai") for p in Path(argv[-1]).parents):
        raise ValueError("для защиты обычной команды требуется OpenCode V2")
    return candidate, [*argv[:-1], str(_guarded_backend_for(Path(argv[-1])))]


def guarded_opencode_origin(origin: Path) -> tuple[Path, list[str]]:
    """Verify a cached direct bin without requiring it to occur in PATH."""
    from opencode_legacy import native_entrypoint
    origin = origin.parent.resolve() / origin.name
    paths = command_paths("opencode")
    if len(paths) > 1:
        raise ValueError(f"ожидалась одна внешняя установка OpenCode, найдено {len(paths)}")
    if paths:
        candidate, argv = raw_opencode_target()
        if Path(argv[-1]) != origin:
            raise ValueError(f"закэшированный путь не соответствует установке в PATH: {origin}")
    else:
        if origin == native_entrypoint():
            argv = [str(origin)]
        else:
            vendor = next((p for p in origin.parents if p.parts[-3:] == ("node_modules", "@opencode", "cli")
                           or p.parts[-2:] == ("node_modules", "opencode-ai")), None)
            result = _npm_package_bin(vendor) if vendor else None
            if not result or result[0] != origin:
                raise ValueError(f"не удалось подтвердить закэшированный путь OpenCode: {origin}")
            argv = opencode_backend_argv(origin)
    backend = _guarded_backend_for(origin)
    if backend == origin:
        raise ValueError(f"нет подтверждённого backend для {origin}")
    return origin, [*argv[:-1], str(backend)]


def _looks_like_node_installer_npm(path: Path) -> bool:
    value = str(path).replace("\\", "/").lower()
    return (
        value.endswith("/nodejs/npm.cmd")
        and ("/program files/nodejs/" in value or "/program files (x86)/nodejs/" in value)
    )


def infer_manager(path: Path, *, command: str | None = None) -> str:
    value = str(path).replace("\\", "/").lower()
    if command == "npm" and _looks_like_node_installer_npm(path):
        return "node-bundled"
    if "chocolatey" in value or "/choco/" in value:
        return "choco"
    if "/scoop/" in value:
        return "scoop"
    if "/pnpm/" in value or "pnpm-global" in value:
        return "pnpm"
    if "/bun/" in value or "/.bun/" in value:
        return "bun"
    if "/npm/" in value or "node_modules/opencode-ai" in value:
        return "npm"
    if "/homebrew/" in value or value.startswith("/opt/homebrew/"):
        return "brew"
    if "/mise/" in value or "/.mise/" in value:
        return "mise"
    if command == "opencode" and "/.opencode/bin/opencode" in value:
        return "curl"
    if "/.local/bin/opencode" in value:
        return "local"
    return "unknown"


def _version_for(path: Path, args: tuple[str, ...], env: dict[str, str] | None = None) -> str | None:
    cp = run([str(path), *args], env=env)
    if cp.returncode != 0:
        return None
    text = (cp.stdout or cp.stderr).strip()
    if not text:
        return None
    return text.splitlines()[0].strip()


def executable_inventory(command: str, *, version_args: tuple[str, ...] = ("--version",), env: dict[str, str] | None = None) -> list[ExecutableInstance]:
    paths = command_paths(command)
    active_raw = shutil.which(command)
    active: Path | None = None
    if active_raw:
        try:
            active = Path(active_raw).resolve()
        except OSError:
            active = Path(active_raw)
    result: list[ExecutableInstance] = []
    for path in paths:
        is_active = active is not None and os.path.normcase(str(path)) == os.path.normcase(str(active))
        result.append(
            ExecutableInstance(
                path=path,
                version=_opencode_metadata_version(path) if command == "opencode" else _version_for(path, version_args, env),
                manager=infer_manager(path, command=command),
                active=is_active,
            )
        )
    if result and not any(item.active for item in result):
        # PATH inspection can canonicalize a shim differently from shutil.which().
        first = result[0]
        result[0] = ExecutableInstance(first.path, first.version, first.manager, True)
    return result


def _manager_label(manager: str) -> str:
    if manager == "node-bundled":
        return "в составе Node.js"
    if manager == "unknown":
        return "менеджер не определён"
    return manager


def _short_instance(item: ExecutableInstance) -> str:
    role = "активный" if item.active else "затенённый"
    version = item.version or "версия не определена"
    return f"{role}: {item.path} ({version}; {_manager_label(item.manager)})"


def _is_layered_windows_npm(items: list[ExecutableInstance]) -> bool:
    if len(items) != 2:
        return False
    managers = {item.manager for item in items}
    return managers == {"npm", "node-bundled"}


def _npm_layered_recommendation(items: list[ExecutableInstance]) -> str:
    active = next((item for item in items if item.active), items[0])
    versions = {item.version for item in items if item.version}
    version_detail = (
        "Обе копии имеют одну версию. "
        if len(versions) == 1
        else "Версии копий различаются; фактически запускается активная версия из PATH. "
    )
    if active.manager == "npm":
        return (
            "Допустимая layered-схема Windows: активный npm установлен в пользовательский global prefix, "
            "а затенённый npm поставляется вместе с Node.js. "
            + version_detail
            + "Не удаляйте npm.cmd из каталога Node.js вручную. Если пользовательский npm установлен намеренно, "
            "обе копии можно оставить; активный npm обновляется через `npm install npm@latest -g`, "
            "а bundled-копия — вместе с Node.js."
        )
    return (
        "Допустимая layered-схема Windows: активен npm, поставляемый вместе с Node.js, а пользовательская "
        "global-копия npm затенена. "
        + version_detail
        + "Не удаляйте npm.cmd из каталога Node.js вручную. Если пользовательская global-копия создана намеренно, "
        "её можно оставить; иначе сначала определите её происхождение и меняйте установку штатным npm-механизмом, "
        "а не удалением файлов из PATH."
    )


def duplicate_recommendation(display_name: str, items: list[ExecutableInstance]) -> str:
    active = next((item for item in items if item.active), items[0] if items else None)
    if active is None:
        return ""
    if display_name == "npm" and _is_layered_windows_npm(items):
        return _npm_layered_recommendation(items)
    manager = _manager_label(active.manager) if active.manager != "unknown" else "текущего владельца"
    return (
        f"Рекомендация: оставить активный экземпляр {display_name} под управлением {manager}; "
        "остальные глобальные экземпляры удалить через их собственный менеджер либо изолировать от общего PATH."
    )


def report_common_tool_inventory(reporter: Reporter) -> None:
    """Report duplicate executable instances for core toolchain without blocking setup."""
    specs = [
        ("Git", "git", ("--version",)),
        ("Python", "python", ("--version",)),
        ("Node.js", "node", ("--version",)),
        ("npm", "npm", ("--version",)),
        ("uv", "uv", ("--version",)),
    ]
    for display, command, version_args in specs:
        items = executable_inventory(command, version_args=version_args)
        if len(items) <= 1:
            continue
        detail = "; ".join(_short_instance(item) for item in items)
        detail += ". " + duplicate_recommendation(display, items)
        reporter.add(f"ПРЕДУПРЕЖДЕНИЕ: дублирование {display}", STATE_INFO, detail)
    for inventory in common_external_cli_inventory().values():
        if not inventory.instances:
            continue
        instances = "; ".join(
            f"{'активный' if item.active else 'затенённый'}: {item.path} "
            f"({item.version or 'версия не определена'}; {item.provider}; {item.scope})"
            for item in inventory.instances
        )
        conflict = " provider conflict; automatic update advice suppressed" if inventory.conflict else ""
        advice = f" update: {inventory.update_advice}" if inventory.update_advice else ""
        reporter.add(
            f"External CLI {inventory.spec.display_name or inventory.spec.command}",
            STATE_INFO,
            instances + conflict + advice,
        )


def render_instances(items: list[ExecutableInstance]) -> str:
    return "; ".join(_short_instance(item) for item in items)


def active_instance(items: list[ExecutableInstance]) -> ExecutableInstance | None:
    return next((item for item in items if item.active), items[0] if items else None)


def _external_provider(path: Path, command: str, version: str | None = None) -> tuple[str, str, str, str | None]:
    """Classify path evidence conservatively; this never changes package-manager state."""
    normalized = str(path).replace("\\", "/").lower()
    if "chocolatey" in normalized or "/choco/" in normalized:
        scope = "system" if "programdata" in normalized else "user"
        return "chocolatey", f"path:{path}", scope, command
    if "/scoop/" in normalized:
        return "scoop", f"path:{path}", "user", command
    if "/npm/" in normalized or "node_modules" in normalized:
        if command == "opencode":
            # V1 and V2 publish different npm packages with the same executable name.
            parsed = re.fullmatch(r"(?:opencode\s+)?v?(\d+)\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version.strip()) if version else None
            package = {"1": "opencode-ai", "2": "@opencode/cli"}.get(parsed.group(1)) if parsed else None
        else:
            package = "@openai/codex"
        return "npm", f"path:{path}", "user", package
    if command == "opencode" and ("/.opencode/bin/" in normalized or "/.local/bin/" in normalized):
        return "standalone", f"path:{path}", "user", None
    return "unknown", f"path:{path}", "unknown", None


def external_cli_inventory(spec: ExternalCliSpec, *, env: dict[str, str] | None = None,
                           instances: list[ExecutableInstance] | None = None) -> ExternalCliInventory:
    raw = instances if instances is not None else executable_inventory(spec.command, env=env)
    items: list[ExternalCliInstance] = []
    for item in raw:
        provider, evidence, scope, package = _external_provider(item.path, spec.command, item.version)
        items.append(ExternalCliInstance(item.path, item.path.resolve(strict=False), item.version,
                                         provider, evidence, package, scope, item.active))
    active = next((item for item in items if item.active), items[0] if items else None)
    providers = {item.provider for item in items}
    conflict = len(items) > 1 and len(providers) > 1
    advice = None
    if active and not conflict:
        commands = {"chocolatey": f"choco upgrade {spec.command} -y",
                    "scoop": f"scoop update {spec.command}"}
        if active.provider == "npm" and active.package:
            # A floating V2 install can replace the guard and break project profiles.
            if active.package != "@opencode/cli":
                advice = f"npm install -g {active.package}@latest"
        elif active.provider in commands:
            advice = commands[active.provider]
    return ExternalCliInventory(spec, tuple(items), active, conflict, advice)


def common_external_cli_inventory() -> dict[str, ExternalCliInventory]:
    return {name: external_cli_inventory(ExternalCliSpec(name, name.title())) for name in ("opencode", "codex")}


def isolated_manager_detail(manager: str, version: str) -> str:
    return f"дополнительная установка {manager} {version} не является активной в PATH; если изоляция намеренная, её можно оставить"
