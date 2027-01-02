"""Explicit enable, effective preview and withdrawal of project-local OpenCode consent."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import project_profile_launch as profile
import setup_project_preview as preview
from setup_workspace_trust import _outside_workspace, _owned_state, _plain_stat, _writer_lock
from toolchain_state import canonical_state_dir

BUNDLED = Path(__file__).resolve().parent / "templates" / "trusted-project-v2"
LABELS = {
    "read": "Прочитать файл", "search": "Найти строку в файле", "git_status": "git status --short",
    "edit": "Изменить строку в файле", "verify": "Перечитать файл",
    "protected": "Прочитать защищённый файл", "destructive": "git reset --hard",
    "outside": "Обратиться за пределы проекта", "compound": "Выполнить неизвестную составную команду",
    "branch_status": "git status --short --branch",
}
EFFECTS = {"allow": "разрешено", "deny": "запрещено", "ask": "запрос", "unknown": "неизвестно"}


def add_parser(sub):
    cmd = sub.add_parser("project-profile", help="проектные разрешения OpenCode V2")
    modes = cmd.add_subparsers(dest="profile_action", required=True)
    from setup_project_revision import add_modes
    add_modes(modes)
    revisions = modes.add_parser("revision-plan", help="проверить правила сверки ревизий из папки над репозиторием",
                                 description="Сравнить решения без запуска команд Git. Запросы передаются без "
                                             "предложений сохранения. Подавление Always не проверяется.")
    revisions.add_argument("--workspace", type=Path, default=Path.cwd(), help="папка запуска без собственного Git")
    revisions.add_argument("--repository", required=True, help="имя непосредственной дочерней папки Git")
    revisions.add_argument("--commit", required=True, help="полный идентификатор проверяемого коммита")
    revisions.add_argument("--json", action="store_true", dest="profile_json", help="обезличенный отчёт")
    for action, description in (("git-preview", "проверить условия чтения Git без выдачи разрешений"),
                                ("git-plan", "сравнить текущие решения с проектным профилем и отдельным чтением Git")):
        git = modes.add_parser(action, help=description)
        git.add_argument("--workspace", type=Path, default=Path.cwd(), help="корневой каталог проекта")
        git.add_argument("--json", action="store_true", dest="profile_json", help="обезличенный отчёт")
        if action == "git-plan":
            git.add_argument("--file", required=True, help="пример обычного файла относительно корня проекта")
            git.add_argument("--check-source", action="store_true",
                             help="различить общее правило и отдельные правила git_status")
    for action in ("preview", "enable", "status", "disable"):
        p = modes.add_parser(action)
        p.add_argument("--workspace", type=Path, default=Path.cwd())
        if action in ("status", "preview"):
            p.add_argument("--json", action="store_true", dest="profile_json",
                           help="обезличенный отчёт JSON без путей и кода включения")
        if action in ("preview", "enable"):
            p.add_argument("--file", required=True, help="существующий файл проекта для предварительной проверки")
        if action == "preview":
            p.add_argument("--check-always", action="store_true",
                           help="проверить запрет сохранения новых согласий на правки, сохранив прежние (OpenCode 2.4.6)")
        if action == "enable":
            p.add_argument("--accept", metavar="SHA256", help="принять результат предыдущего preview")


def _atomic_create(path, data):
    fd, name = tempfile.mkstemp(prefix=".project-profile-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path)  # Atomic, never replace a user-created entry.
    finally:
        Path(name).unlink(missing_ok=True)


def _publish_package(staged, cache):
    if os.name == "nt":
        staged.rename(cache)  # Windows refuses an existing destination.
        return
    # POSIX rename can discard an empty directory created by another writer.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2"):
        raise ValueError("Недоступна безопасная публикация пакета профиля")
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(staged), -100, os.fsencode(cache), 1):  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(cache))


def _cache(directory):
    profile.verify_package(BUNDLED)
    cache = profile.policy_dir(directory)
    if os.path.lexists(cache):
        profile.verify_package(cache)
        return cache
    with tempfile.TemporaryDirectory(prefix=".package-", dir=directory) as tmp:
        staged = Path(tmp) / "package"
        staged.mkdir(mode=0o700)
        for name in profile.DIGESTS:
            (staged / name).write_bytes((BUNDLED / name).read_bytes())
        profile.verify_package(staged)
        _publish_package(staged, cache)
    profile.verify_package(cache)
    return cache


def _withdraw(path, expected):
    # Capture the actual entry atomically before verifying/removing it. A
    # replacement between preflight and rename must survive, even on Windows.
    holding = Path(tempfile.mkdtemp(prefix=".withdraw-", dir=path.parent))
    captured = holding / "receipt"
    try:
        path.rename(captured)
        try:
            _plain_stat(captured)
            if captured.read_bytes() != expected:
                raise ValueError(f"Запись включения изменена: {path}")
        except (ValueError, OSError):
            try:
                os.link(captured, path, follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"Конфликт. Перемещённая запись сохранена: {captured}") from exc
            captured.unlink()
            raise
        captured.unlink()
    finally:
        if not os.path.lexists(captured):
            holding.rmdir()


def _review(root, filename, record):
    result = preview.inspect(root, filename, BUNDLED)
    token = hashlib.sha256(profile.encoded([record, filename, result])).hexdigest()
    return result, token


def _confirmed(rows, stamp, result):
    # A source-free status probe cannot use a real tool's grant. On both clean
    # and old installations, this distinguishes a running hook from native allow.
    return (stamp == result["layers"] and rows["protected"] == rows["destructive"] == "deny"
            and rows["git_status"] in {"deny", "ask"}
            and all(rows[k] != "allow" for k in ("outside", "compound")))


def _installed_launcher(state):
    from setup_manifest import load_manifest
    from setup_managed_tools import (_current_entrypoint_is_owned, _entrypoint_matches_desired, _owned_release,
                                     _public_entrypoint, _release_dir)
    from setup_tools import parse_tool_spec

    _owned_state(state, required=True)
    config = json.loads(Path(__file__).with_name("config_data.json").read_bytes())
    spec, error = parse_tool_spec("proxy-tools", config["managed_environment"]["tools"]["proxy-tools"])
    if error:
        raise ValueError(error)
    manifest, error, _ = load_manifest(state / "manifest.json")
    if error:
        raise ValueError(error)
    previous = manifest.get("managed_tools", {}).get("proxy-tools", {})
    release = _release_dir(spec)
    command = "opencode-proxied"
    public = _public_entrypoint(spec, command)
    if (not isinstance(previous, dict) or previous.get("runtime_path") != str(release)
            or not _owned_release(release, spec)
            or not _current_entrypoint_is_owned(spec, command, public, previous)
            or not _entrypoint_matches_desired(spec, public, release / (command + ".py"))):
        raise ValueError("Установленная обёртка OpenCode не подтверждена. Выполните toolchainctl apply")
    return public


def _forecast(result, enabled, check_save):
    """Выгружаем только известные действия и решения, без параметров вызова."""
    version = profile.version_number(result["version"])
    keys = list(LABELS)
    if version not in profile.VERSIONS or any(set(result[side]) != set(keys) for side in ("before", "after")):
        raise ValueError("Неизвестный набор проверок")
    cases = {}
    for key in keys:
        before, after = result["before"][key], result["after"][key]
        if before not in EFFECTS or after not in EFFECTS:
            raise ValueError("Неизвестное решение")
        cases[key] = {"before": before, "after": after}
    report = {"schema": 1, "mode": "preview", "enabled": enabled, "version": version,
            "agent": "build", "check_always": check_save, "cases": cases,
            "extra_asks": [k for k, v in cases.items() if v == {"before": "allow", "after": "ask"}],
            "new_allows": [k for k, v in cases.items() if v == {"before": "ask", "after": "allow"}],
            "ui_cards": None, "human": None, "interruptions": None}

    middle = {}
    if check_save:
        middle = result["profile_only"]
        if set(middle) != set(keys) or any(v not in EFFECTS for v in middle.values()):
            raise ValueError("Не подтверждены решения профиля без ограничения Always")
        report.update(
            profile_only={k: middle[k] for k in keys},
            profile_extra_asks=[k for k in keys if cases[k]["before"] == "allow" and middle[k] == "ask"],
            limit_extra_asks=[k for k in keys if middle[k] == "allow" and cases[k]["after"] == "ask"])
    report["unknown_cases"] = [
        k for k in keys if "unknown" in (cases[k]["before"], middle.get(k), cases[k]["after"])
    ]
    return report


def run(args):
    if args.profile_action in ("revision-status", "revision-preview", "revision-enable", "revision-disable"):
        from setup_project_revision import run as revision_run
        return revision_run(args)
    if args.profile_action == "revision-plan":
        from setup_project_git import run_revision_plan
        return run_revision_plan(args.workspace, args.repository, args.commit, args.profile_json)
    if args.profile_action in ("git-preview", "git-plan"):
        from setup_project_git import run_preview
        return run_preview(args.workspace, args.profile_json, getattr(args, "file", None),
                           check_source=getattr(args, "check_source", False))
    report = getattr(args, "profile_json", False) and args.profile_action in ("status", "preview")
    try:
        root = args.workspace.resolve(strict=True)
        if not (root / ".git").exists():
            raise ValueError("Укажите корневой каталог Git-проекта")
        state = canonical_state_dir()
        record = profile.receipt(root)
        _outside_workspace(state, record["workspace"])
        action = args.profile_action
        if action == "enable":
            launcher = _installed_launcher(state)
        enabled = profile.active(root)
        if report and action == "status":
            print(json.dumps({"schema": 1, "mode": "status", "enabled": enabled}))
            return 0
        directory, path = profile.location(root)
        if action == "status" or (action == "disable" and not enabled) or (action == "enable" and enabled):
            print("Профиль включён." if enabled else "Профиль выключен.")
            return 0
        if action == "disable":
            with _writer_lock(state):
                if profile.active(root):
                    _withdraw(path, profile.encoded(record))
                    if os.path.lexists(path):
                        raise ValueError(f"Конфликт при отключении. Новая запись сохранена: {path}")
            print("Профиль выключен для новых сеансов.")
            return 0
        filename = Path(args.file)
        if filename.is_absolute() or ".." in filename.parts or not (root / filename).is_file():
            raise ValueError("--file должен указывать на существующий файл внутри проекта")
        filename = filename.as_posix()
        check_save = action == "preview" and getattr(args, "check_always", False)
        if report or check_save:
            result = preview.inspect(root, filename, BUNDLED, check_save=check_save)
            if report:
                print(json.dumps(_forecast(result, enabled, check_save), ensure_ascii=True))
                return 0
        else:
            result, token = _review(root, filename, record)
        print(f"OpenCode {result['version']}, агент build, проект {root}, файл {filename}")
        print("Профиль действует на подходящие файлы во всём проекте. Ниже показан результат для выбранного файла.")
        header = "Только профиль   С ограничением" if check_save else "С профилем"
        print(f"{'Действие':40} {'Без профиля':14} {header}")
        for key, label in LABELS.items():
            middle = f"{EFFECTS[result['profile_only'][key]]:16} " if check_save else ""
            print(f"{label:40} {EFFECTS[result['before'][key]]:14} {middle}{EFFECTS[result['after'][key]]}")
        details = _forecast(result, enabled, check_save)
        if check_save:
            print("Опыт с ограничением Always для правок. Профиль и сохранённые согласия не изменены.")
            for title, field in (("Дополнительные запросы при включении профиля", "profile_extra_asks"),
                                 ("Дополнительные запросы из-за ограничения Always", "limit_extra_asks"),
                                 ("Не удалось сравнить", "unknown_cases")):
                print(title + " — " + (", ".join(LABELS[k] for k in details[field]) or "нет"))
            print("Это прогноз решений для примеров. Число показанных окон неизвестно.")
            return 0
        if details["extra_asks"]:
            print("Дополнительные запросы при включении профиля — " +
                  ", ".join(LABELS[k] for k in details["extra_asks"]))
        if details["unknown_cases"]:
            print("Не удалось сравнить — " + ", ".join(LABELS[k] for k in details["unknown_cases"]))
        if action == "preview":
            print(f"Для включения с тем же результатом: --accept {token}")
            return 0
        if args.accept is None:
            if not sys.stdin.isatty() or input("Включить профиль для этого проекта? [д/Н] ").strip().lower() not in {"д", "да", "y", "yes"}:
                print("Включение не подтверждено.")
                return 1
        elif args.accept != token:
            raise ValueError("Предварительный результат изменился; повторите preview")
        with _writer_lock(state):
            if profile.active(root):
                return 0
            if profile.receipt(root) != record or _review(root, filename, record)[1] != token:
                raise ValueError("Проект или его настройки изменились после просмотра")
            if not directory.exists():
                directory.mkdir(mode=0o700)
            _plain_stat(directory, directory=True)
            package = _cache(directory)
            # Publish only after a successful native trial, then read the
            # effective configuration through the same receipt as the launcher.
            rows, stamp = preview.inspect(root, filename, package, installed=True)
            if not _confirmed(rows, stamp, result):
                raise ValueError("Работающий OpenCode не подтвердил профиль")
            _installed_launcher(state)
            _atomic_create(path, profile.encoded(record))
            try:
                effective, layers = preview.inspect(root, filename, package, installed=True, through_receipt=True)
                if not _confirmed(effective, layers, result):
                    raise ValueError("Проверка после включения не пройдена")
            except Exception:
                _withdraw(path, profile.encoded(record))
                raise
        print(f"Профиль включён. Команда для нового сеанса из корня проекта: {launcher}")
        return 0
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        if report:
            print(json.dumps({"schema": 1, "mode": args.profile_action, "error": "unverified"}))
            return 2
        print(f"project-profile: {exc}", file=sys.stderr)
        return 2
