"""Explicit registration and withdrawal. Never write OpenCode rules or workspace trust."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import sys
import tempfile
import zlib

import project_profile_launch as profile
import proxy_tools
import setup_project_git as git
from setup_project_git import require
from setup_project_profile import _installed_launcher, _publish_package
from setup_workspace_trust import WorkspaceTrustProvider, _outside_workspace, _plain_stat, _writer_lock, observe_workspace
from toolchain_state import canonical_state_dir


def add_modes(modes):
    for action, help_text in (("revision-preview", "проверить возможность подключения git_revision"),
                              ("revision-enable", "подключить git_revision без изменения разрешений"),
                              ("revision-status", "проверить регистрацию git_revision"),
                              ("revision-disable", "отключить git_revision без удаления доверия")):
        parser = modes.add_parser(action, help=help_text)
        parser.add_argument("--workspace", type=Path, default=Path.cwd())
        if action in ("revision-enable", "revision-preview"):
            parser.add_argument("--repository", required=True, help="имя непосредственной дочерней копии")
        if action == "revision-enable":
            parser.add_argument("--accept", help="отпечаток из revision-preview")
        else:
            parser.add_argument("--json", dest="profile_json", action="store_true")


class Incompatible(ValueError):
    """Fixed diagnostic codes only. Do not copy paths or configuration into reports."""


def inspect(root, name):
    require(profile.valid_repository(name))
    if not callable(getattr(hashlib, "file_digest", None)):
        raise Incompatible("python_digest")
    state = canonical_state_dir()
    target = root / name
    _plain_stat(target, directory=True)
    require(target.resolve(strict=True) == target)
    observed = observe_workspace(str(target))
    _outside_workspace(state, observed)
    fact = WorkspaceTrustProvider().lookup(observed)
    if not fact or "git_read" not in fact["scopes"]:
        raise Incompatible("git_read")
    if profile.active(root) or profile.active(target):
        raise Incompatible("profile_conflict")
    _installed_launcher(state)
    initial = git.revision_conditions(root, name)
    require(initial["trusted"] and not initial["child_profile"])
    files = profile.revision_sources(root)
    require(files["bridge.py"].parents[2] == git.CORE)
    reader = runpy.run_path(str(files["revision_reader.py"]))
    binding = reader["observe"](root, name)
    stamp, refs = reader["snapshot"](root / name / ".git")
    require(stamp == binding["metadata"] and all(refs))
    # No Git invocation. Exercise both effective native decisions on today's HEAD.
    plan = git.revision_plan(root, name, refs[0])
    require(plan["git_read_confirmed"] and not plan["child_profile_enabled"])
    conditions = {k: v["permissions"] for k, v in plan["cases"].items()}
    try:
        loose = reader["loose_commit"](root / name / ".git", refs[0]) is not None
    except (ValueError, OSError, zlib.error):
        loose = False
    require(reader["observe"](root, name) == binding and git.revision_conditions(root, name) == initial)
    report = dict(permissions=conditions, head_loose=loose,
                  eligible=loose and conditions == {"refs": "allow", "verify": "allow"}, version=plan["version"])
    record = dict(schema="revision/1", root=str(root), parent=binding["parent"],
                  repository=name, target=binding["target"])
    digest = hashlib.sha256(profile.encoded([record, stamp, initial["core"], report, plan])).hexdigest()
    return report, record, digest


def withdraw(root, expected=None):
    # Detach by rename before deleting. Never follow or erase an unknown package.
    path = profile.revision_location(root)
    _plain_stat(path.parent, directory=True)
    _plain_stat(path, directory=True)
    if expected is None:
        marker = path / "activation.json"
        require(_plain_stat(marker).st_size <= 16384)
        owner = json.loads(marker.read_bytes())
        require(owner["schema"] == "revision/1" and owner["root"] == str(root))
    saved = path.with_name(".revoked-" + secrets.token_hex(16))
    _publish_package(path, saved)
    try:
        _plain_stat(saved, directory=True)
        if expected is None:
            marker = saved / "activation.json"
            require(_plain_stat(marker).st_size <= 16384)
            record = json.loads(marker.read_bytes())
            require(record["schema"] == "revision/1" and record["root"] == str(root))
            expected = profile.revision_package(root, record)
        require({f.name for f in saved.iterdir()} == set(expected))
        for name, body in expected.items():
            f = saved / name
            require(_plain_stat(f).st_size == len(body) and f.read_bytes() == body)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        return "detached"
    for name in expected:
        (saved / name).unlink()
    saved.rmdir()
    return "disabled"


def enable(root, name, accept):
    report, record, digest = inspect(root, name)
    require(report["eligible"])
    print(f"OpenCode 2.4.6 build. Каталог сеанса {root}. Только копия {root / name}.")
    print("Сверка HEAD и origin/main и локальная проверка полных идентификаторов коммитов.")
    print("До revision-disable или отзыва git_read. Разрешения не изменяются.")
    if accept is None:
        require(sys.stdin.isatty() and input("Подключить? [д/Н] ").strip().lower() in {"д", "да", "y", "yes"})
    else:
        require(accept == digest)
    path = profile.revision_location(root)
    with _writer_lock(canonical_state_dir()):
        require(not os.path.lexists(path))
        require(inspect(root, name) == (report, record, digest))
        record["generation"] = secrets.token_hex(16)
        files = profile.revision_package(root, record)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        _plain_stat(path.parent, directory=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            package = Path(tmp) / "policy"
            package.mkdir(mode=0o700)
            for filename, body in files.items():
                (package / filename).write_bytes(body)
            _publish_package(package, path)
        try:
            require(profile.revision_record(root) == record)
            with proxy_tools.project_probe_environment() as env:
                command = git.revision_launch(root)[0]
                version = git.probe_version(root, env, command)
                overlay = profile.for_launch(env, [str(root)], version, verified=True)
                with git.server(command, root, overlay) as api:
                    git.layers(api, True)
            require(profile.revision_record(root) == record)
        except BaseException:
            withdraw(root, files)
            raise
    print("Подключено для новых сеансов в этой папке. Отключение — project-profile revision-disable.")


def run(args):
    action = args.profile_action
    machine = getattr(args, "profile_json", False)
    def output(status, **fields):
        data = {"schema": 1, "mode": action, "status": status, **fields}
        if machine:
            print(json.dumps(data))
        else:
            print("git_revision — " + {
                "disabled": "отключён", "registered": "зарегистрирован",
                "detached": "отключён, изменённые файлы оставлены отдельно",
                "eligible": "условия подключения выполнены", "blocked": "сохранены исходные ограничения",
                "unverified": "условия не подтверждены. Проверьте установку, версию, git_read и область проекта.",
            }[status])
            if fields:
                print(json.dumps(fields))

    try:
        root = args.workspace.absolute()
        require(str(root.resolve(strict=True)) == str(root))
        state = canonical_state_dir()
        _outside_workspace(state, observe_workspace(str(root)))
        path = profile.revision_location(root)
        if action == "revision-disable":
            with _writer_lock(state):
                output(withdraw(root) if os.path.lexists(path) else "disabled")
            return 0
        row = profile.revision_record(root)
        if action == "revision-status" and not row:
            output("disabled")
            return 0
        if action == "revision-enable":
            if row:
                require(row["repository"] == args.repository)
                report, record, digest = inspect(root, args.repository)
                require({**record, "generation": row["generation"]} == row and report["eligible"])
                require(args.accept is None or args.accept == digest)
                require(profile.revision_record(root) == row)
                output("registered", **report)
            else:
                enable(root, args.repository, args.accept)
            return 0
        name = row["repository"] if action == "revision-status" else args.repository
        require(not row or row["repository"] == name)
        report, record, stamp = inspect(root, name)
        if row:
            require({**record, "generation": row["generation"]} == row)
            output("registered" if report["eligible"] else "blocked", registered=True, **report)
        else:
            output("eligible" if report["eligible"] else "blocked", **report)
            if not machine and report["eligible"]:
                print(f"Папка {root}, копия {name}. Для revision-enable с теми же параметрами — --accept {stamp}")
        return 0
    except Incompatible as exc:
        output("unverified", reason=exc.args[0])
        return 2
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, EOFError,
            http.client.HTTPException, subprocess.SubprocessError):
        output("unverified")
        return 2
