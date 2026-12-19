"""Чтение состояния обычного проекта. Подключается только проверенным запускателем."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from threading import Thread

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE))

from setup_workspace_trust import WorkspaceTrustProvider, observe_workspace, _plain_stat
from toolchain_state import canonical_state_dir

LIMIT = 65536
PRIVATE = re.compile(r"^(\.|agents\.md$|claude\.md$|opencode\.|id_rsa|id_ed25519)|"
                     r"credential|password|secret|token|\.(env|key|pem|p12|pfx)(\.|$)", re.I)


def protected_path(name):
    # Как и в профиле OpenCode, проверяем каждую часть пути, включая каталоги.
    return any(PRIVATE.search(part) for part in name.split("/"))


def require(ok):
    if not ok:
        raise ValueError("Условия чтения состояния Git не выполнены")


def regular(path, limit=LIMIT):
    before = _plain_stat(path)
    require(before.st_size <= limit and path.resolve(strict=True) == path)
    with path.open("rb") as stream:
        require(os.path.samestat(before, os.fstat(stream.fileno())))
        data = stream.read(limit + 1)
    require(len(data) == before.st_size and os.path.samestat(before, _plain_stat(path)))
    return data


def identity(path, *, directory=False):
    info = path.lstat()
    require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            and info.st_ino and not getattr(info, "st_file_attributes", 0) & 0x400
            and path.resolve(strict=True) == path)
    # JavaScript теряет точность для некоторых 64-битных номеров файлов.
    return f"{info.st_dev}:{info.st_ino}"


def executable():
    if sys.platform == "win32":
        return Path(r"C:\Program Files\Git\cmd\git.exe")
    require(sys.platform == "linux")
    return Path("/usr/bin/git")


def binding(root):
    meta = root / ".git"
    git = executable()
    require(root.is_absolute() and root.resolve(strict=True) == root
            and not any(p.is_relative_to(root) for p in (HERE, git, canonical_state_dir().resolve())))
    observed = observe_workspace(str(root))
    result = {"workspace": observed, "meta": identity(meta, directory=True),
              "objects": identity(meta / "objects", directory=True), "git": identity(git),
              "state": str(canonical_state_dir())}
    with git.open("rb") as stream:
        result["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    fact = WorkspaceTrustProvider().lookup(observed)
    require(fact is not None and "git_read" in fact["scopes"])
    return result


def prepare(root):
    """Вызов со стороны запускателя. Нет выбора программы, реестра или каталога моделью."""
    record = binding(root)
    return {"python": str(Path(sys.executable).resolve(strict=True)), "reader": str(HERE / "project_git_status.py"),
            "digest": hashlib.sha256(regular(HERE / "project_git_status.py")).hexdigest(),
            "binding": record}


def local_rules(meta):
    # В новый конфигурационный файл попадают только значения из этого закрытого списка.
    allowed = {b"autocrlf": (b"true", b"false", b"input"), b"filemode": (b"true", b"false"),
               b"ignorecase": (b"true", b"false")}
    rules = {b"filemode": b"false", b"ignorecase": b"true"} if sys.platform == "win32" else {}
    core = False
    for raw in regular(meta / "config").splitlines():
        line = raw.strip().lower()
        if line.startswith(b"["):
            core = bool(re.fullmatch(rb"\[\s*core\s*\]\s*([#;].*)?", line))
        elif core:
            name, _, raw_value = line.partition(b"=")
            name = name.strip()
            if name in allowed:
                value = re.split(rb"[#;]", raw_value, maxsplit=1)[0].strip()
                require(value in allowed[name])
                rules[name] = value
    config = b"[core]\n" + b"".join(b" " + k + b" = " + v + b"\n" for k, v in sorted(rules.items()))
    exclude = meta / "info" / "exclude"
    return config, regular(exclude) if os.path.lexists(exclude) else b""


def snapshot(root):
    meta = root / ".git"
    for extra in ("commondir", "config.worktree", "index.lock", "info/sparse-checkout",
                  "objects/info/alternates", "objects/info/http-alternates", "modules", "shallow"):
        require(not os.path.lexists(meta / extra))
    require(not os.path.lexists(root / ".gitmodules"))
    head = regular(meta / "HEAD", 512).rstrip(b"\r\n")
    require(re.fullmatch(rb"ref: refs/heads/[A-Za-z0-9_][A-Za-z0-9_./-]*", head)
            and b".." not in head and b"//" not in head and not head.endswith((b"/", b".", b".lock")))
    ref = head[5:]
    path = meta / ref.decode("ascii")
    if os.path.lexists(path):
        value = regular(path, 64).strip()
    else:
        matches = [line[:40] for line in regular(meta / "packed-refs", 2**20).splitlines()
                   if line[40:] == b" " + ref]
        require(len(matches) == 1)
        value = matches[0]
    require(re.fullmatch(rb"[0-9a-f]{40}", value) and not protected_path(ref.decode("ascii")))
    index = regular(meta / "index", 16 * 2**20)
    require(index[:4] == b"DIRC" and int.from_bytes(index[4:8], "big") in (2, 3, 4))
    return head, value, index, local_rules(meta)


def run_bounded(argv, directory, env):
    with subprocess.Popen(argv, cwd=directory, env=env, shell=False, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        outputs = {}

        def drain(key, stream, limit):
            data = stream.read(limit + 1)
            if len(data) > limit:
                child.kill()
                return
            outputs[key] = data

        workers = [Thread(target=drain, args=(k, stream, size), daemon=True) for k, stream, size in
                   (("status", child.stdout, LIMIT), ("events", child.stderr, 4 * LIMIT))]
        for worker in workers:
            worker.start()
        try:
            require(child.wait(timeout=12) == 0)
        finally:
            if child.poll() is None:
                child.kill()
            for worker in workers:
                worker.join(timeout=1)
        require(len(outputs) == 2)
    events = [json.loads(line) for line in outputs["events"].splitlines()]
    names = [e["event"] for e in events]
    require(names.count("start") == 1 and not set(names) & {"child_start", "child_exit", "exec", "error", "alias"}
            and [e["name"] for e in events if e["event"] == "cmd_name"] == ["status"]
            and [e["code"] for e in events if e["event"] == "exit"] == [0])
    return outputs["status"]


def display(data, branch, head):
    require(not data or data.endswith(b"\0"))
    rows = data.decode("utf-8").split("\0")[:-1]
    require(len(rows) <= 512)
    if branch:
        require(rows and rows[0] == "## " + head.decode("ascii").removeprefix("ref: refs/heads/"))
    for row in rows[int(branch):]:
        require(re.fullmatch(r"[ MADUT?!]{2} [^\x00-\x1f\x7f]+", row)
                and row[3:].isprintable() and "\\" not in row and not protected_path(row[3:]))
    return "\n".join(rows)


def read_status(root, record, mode):
    require(mode in ("short", "branch") and binding(root) == record)
    head, value, index, rules = snapshot(root)
    branch = mode == "branch"
    # Снимок для чтения. Конфигурация, хуки и ссылки на программы из проекта не копируются.
    with tempfile.TemporaryDirectory() as temp:
        private = Path(temp).resolve()
        require(not private.is_relative_to(root))
        meta = private / "metadata"
        (meta / "refs").mkdir(parents=True)
        (meta / "objects").mkdir()
        (meta / "config").write_bytes(rules[0])
        (meta / "info").mkdir()
        (meta / "info/exclude").write_bytes(rules[1])
        (meta / "HEAD").write_bytes(head + b"\n")
        (meta / "packed-refs").write_bytes(value + b" " + head[5:] + b"\n")
        (meta / "index").write_bytes(index)
        git = executable()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(PATH=str(git.parent), HOME=temp, USERPROFILE=temp, TMPDIR=temp, TMP=temp, TEMP=temp,
                   LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1",
                   GIT_DIR=str(meta), GIT_WORK_TREE=str(root), GIT_OBJECT_DIRECTORY=str(root / ".git/objects"),
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", GIT_TRACE2_EVENT="2", GIT_NO_LAZY_FETCH="1")
        argv = [str(git), "--no-pager", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                "--no-renames", "--ignore-submodules=all"]
        if branch:
            argv.append("--branch")
        require(binding(root) == record)
        data = run_bounded(argv, private, env)
        require(binding(root) == record and snapshot(root) == (head, value, index, rules))
        return display(data, branch, head)


def main():
    try:
        require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
        raw = sys.stdin.buffer.read(LIMIT + 1)
        require(len(raw) <= LIMIT)
        request = json.loads(raw)
        require(set(request) == {"binding", "mode"})
        result = read_status(Path.cwd(), request["binding"], request["mode"])
        print(json.dumps({"text": result}))
        return 0
    except Exception:
        print('{"error":"unavailable"}')
        return 2


if __name__ == "__main__":
    sys.exit(main())
