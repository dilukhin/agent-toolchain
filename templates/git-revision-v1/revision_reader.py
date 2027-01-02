"""Два локальных rev-parse. Привязку выдаёт проверенный запускатель, а не модель."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zlib

if __name__ == "__main__":
    # В составе закреплённого ядра: templates/git-revision-v1/revision_reader.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import project_profile_launch as profile
import project_git_status as reader
from project_git_status import require

OID = re.compile(r"[0-9a-f]{40}")
REFS = ("refs/heads/main", "refs/remotes/origin/main")
CONFIGS = (".opencode", "opencode.json", "opencode.jsonc", ".opencode.json", ".opencode.jsonc",
           "tui.json", "tui.jsonc")
LIMIT = 1024 * 1024


def arguments(request):
    if type(request) is dict:
        if request == {"mode": "refs"}:
            return ["HEAD", "origin/main"]
        if (set(request) == {"mode", "oid"} and request["mode"] == "verify"
                and isinstance(request["oid"], str) and OID.fullmatch(request["oid"])):
            return ["--verify", "--quiet", "--end-of-options", request["oid"] + "^{commit}"]
    raise ValueError("Неизвестный запрос проверки ревизий")


def present(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def directory(path):
    result = reader.identity(path, directory=True)
    require(str(path.resolve(strict=True)) == str(path))
    return result


def live_binding(parent, repository):
    require(isinstance(repository, str) and re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,62}", repository)
            and not re.fullmatch("con|prn|aux|nul|com[0-9]|lpt[0-9]", repository.lower()))
    require(parent.is_absolute())
    identity = directory(parent)
    parent_git = None
    for folder in (parent, *parent.parents):
        if present(folder / ".git"):
            require(folder == parent)
            parent_git = directory(parent / ".git")
            break
    target = parent / repository
    directory(target)
    require(not any(present(target / name) for name in (*CONFIGS, ".gitmodules")))
    require(profile.active(target) is False)
    return {"parent": identity, "parent_git": parent_git, "repository": repository,
            "target": reader.binding(target)}


def config_ok(data):
    # Значения не передаются Git. Не принимаем include, расширения и исполняемые настройки.
    keys = {b"[core]": {b"repositoryformatversion", b"filemode", b"bare", b"logallrefupdates",
                       b"symlinks", b"ignorecase", b"autocrlf"},
            b'[remote "origin"]': {b"url", b"fetch"},
            b'[branch "main"]': {b"remote", b"merge"}}
    section = None
    seen = set()
    for raw in data.split(b"\n"):
        line = raw.strip()
        if not line or line.startswith((b"#", b";")):
            continue
        require(b"\0" not in line and not line.endswith(b"\\"))
        if line.startswith(b"["):
            section = line.lower()
            require(section in keys)
        else:
            name, sep, value = line.partition(b"=")
            name, value = name.lower().strip(), value.strip()
            require(sep and value and name in keys.get(section, ()) and (section, name) not in seen)
            seen.add((section, name))
            if section == b"[core]":
                allowed = {b"repositoryformatversion": (b"0",), b"bare": (b"false",),
                           b"autocrlf": (b"false", b"true", b"input")}
                require(value.lower() in allowed.get(name, (b"true", b"false")))
    require((b"[core]", b"repositoryformatversion") in seen)


def packed_refs(content, forbidden):
    require(not content or content.endswith(b"\n"))
    refs = {}
    previous = None
    sorted_refs = False
    peeled = False
    for i, line in enumerate(content.split(b"\n")[:-1]):
        if i == 0 and line.startswith(b"# pack-refs with:"):
            flags = line[len(b"# pack-refs with:"):].split(b" ")
            require(set(flags) <= {b"", b"peeled", b"fully-peeled", b"sorted"})
            sorted_refs = b"sorted" in flags
            continue
        if re.fullmatch(rb"\^[0-9a-f]{40}", line):
            require(previous and previous.startswith("refs/tags/") and not peeled)
            peeled = True
            continue
        require(re.fullmatch(rb"[0-9a-f]{40} refs/[A-Za-z0-9_./-]+", line))
        ref = line[41:].decode("ascii")
        parts = ref.split("/")
        require(all(p and not p.startswith(".") and not p.endswith((".", ".lock")) for p in parts)
                and ".." not in ref and ref not in refs and ref not in forbidden
                and not ref.startswith("refs/replace/")
                and (not sorted_refs or not previous or previous < ref))
        for name in REFS:
            require(not (ref.startswith(name + "/") or name.startswith(ref + "/")))
        previous, peeled = ref, False
        refs[ref] = line[:40].decode("ascii")
    return refs


def snapshot(meta):
    # Конечный набор путей, без рекурсии и без перечисления объектов.
    directory(meta)
    directories = {}
    for key in ("objects", "refs", "refs/heads", "refs/remotes", "refs/remotes/origin",
                "objects/info", "objects/pack", "refs/tags", "refs/tags/origin",
                "refs/heads/origin", "refs/origin", "origin", "info"):
        if key in ("objects", "refs") or present(meta / key):
            directories[key] = directory(meta / key)
    forbidden = ("commondir", "config.worktree", "objects/info/alternates", "objects/info/http-alternates",
                 "shallow", "modules", "refs/replace", "info/grafts", "packed-refs.lock", "HEAD.lock",
                 "refs/heads/main.lock", "refs/remotes/origin/main.lock", "origin/main", "refs/origin/main",
                 "refs/heads/origin/main", "refs/tags/origin/main", "refs/HEAD", "refs/heads/HEAD",
                 "refs/tags/HEAD", "refs/remotes/HEAD")
    require(not any(present(meta / key) for key in forbidden))
    config = reader.regular(meta / "config")
    config_ok(config)
    require(reader.regular(meta / "HEAD", 512) in (b"ref: refs/heads/main\n", b"ref: refs/heads/main\r\n"))
    path = meta / "packed-refs"
    content = reader.regular(path, LIMIT) if present(path) else b""
    packed = packed_refs(content, forbidden)
    values = []
    for ref in REFS:
        path = meta / ref
        value = packed.get(ref)
        if present(path):
            require(str(path.resolve(strict=True)) == str(path))
            data = reader.regular(path, 64)
            require(re.fullmatch(rb"[a-f0-9]{40}\r?\n", data))
            value = data[:40].decode("ascii")
        require(value is None or value != "0" * 40)
        values.append(value)
    require(values[0] is not None)
    # В привязке нет ссылок, адресов remote, содержимого конфигурации и объектов.
    stamp = hashlib.sha256(json.dumps([directories, values, hashlib.sha256(content).hexdigest(),
                                      hashlib.sha256(config).hexdigest()], sort_keys=True).encode()).hexdigest()
    return stamp, values


def metadata_stamp(meta):
    return snapshot(meta)[0]


def observe(parent, repository="repo"):
    before = live_binding(parent, repository)
    metadata = metadata_stamp(parent / repository / ".git")
    # Последним проверяем действующее git_read после чтения метаданных.
    require(live_binding(parent, repository) == before)
    return {**before, "metadata": metadata}


def loose_commit(meta, oid):
    folder = meta / "objects" / oid[:2]
    if present(folder):
        directory(folder)
        path = folder / oid[2:]
        if present(path):
            compressed = reader.regular(path, LIMIT)
            inflater = zlib.decompressobj()
            try:
                raw = inflater.decompress(compressed, LIMIT + 1)
            except zlib.error:
                raise ValueError("Повреждён сжатый объект") from None
            require(len(raw) <= LIMIT and inflater.eof and not inflater.unused_data)
            prefix, sep, body = raw.partition(b"\0")
            require(sep and prefix == b"commit " + str(len(body)).encode("ascii")
                    and re.match(rb"tree [0-9a-f]{40}\n", body) and hashlib.sha1(raw).hexdigest() == oid)
            return compressed
    # Не подменяем неподдерживаемый пакет отсутствием коммита.
    packs = meta / "objects/pack"
    if present(packs):
        directory(packs)
        with os.scandir(packs) as entries:
            require(next(entries, None) is None)
    return None


def projection(meta, binding, request):
    stamp, refs = snapshot(meta)
    require(stamp == binding["metadata"])
    if request["mode"] == "refs":
        require(all(refs))
        return refs, None
    return refs, loose_commit(meta, request["oid"])


def materialize(private, refs, request, commit):
    meta = private / ".git"
    (meta / "objects").mkdir(parents=True)
    (meta / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    for ref, value in zip(REFS, refs, strict=True):
        if value is not None:
            path = meta / ref
            path.parent.mkdir(parents=True)
            path.write_bytes((value + "\n").encode("ascii"))
    if commit is not None:
        oid = request["oid"]
        folder = meta / "objects" / oid[:2]
        folder.mkdir()
        (folder / oid[2:]).write_bytes(commit)
    return meta


def read(parent, binding, request):
    args = arguments(request)
    repository = binding["repository"]
    require(observe(parent, repository) == binding)
    meta = parent / repository / ".git"
    snapshot_before = projection(meta, binding, request)
    refs, commit = snapshot_before
    git = reader.executable()
    require(reader.identity(git) == binding["target"]["git"])
    with tempfile.TemporaryDirectory() as temp:
        private = Path(temp).resolve(strict=True)
        require(not private.is_relative_to(parent))
        isolated = materialize(private, refs, request, commit)
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(PATH=str(git.parent), HOME=temp, USERPROFILE=temp, TMPDIR=temp, TEMP=temp, TMP=temp,
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
                   GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_TRACE2_EVENT="2", LC_ALL="C",
                   GIT_DIR=str(isolated), GIT_WORK_TREE=str(private))
        argv = [str(git), "--no-pager", "--no-optional-locks", "--no-replace-objects",
                "rev-parse", *args]
        require(projection(meta, binding, request) == snapshot_before)
        require(observe(parent, repository) == binding)
        result = subprocess.run(argv, cwd=private, shell=False, env=env, stdin=subprocess.DEVNULL,
                                timeout=10, capture_output=True)
        require(len(result.stdout) <= 84 and len(result.stderr) <= 65536)
        events = [json.loads(line) for line in result.stderr.splitlines()]
        names = [e["event"] for e in events]
        require([name for name in names if name in ("start", "cmd_name", "exit")]
                == ["start", "cmd_name", "exit"] and
                not set(names) & {"child_start", "child_exit", "exec", "error", "alias"} and
                [e["name"] for e in events if e["event"] == "cmd_name"] == ["rev-parse"] and
                [e["code"] for e in events if e["event"] == "exit"] == [result.returncode])
        require(projection(meta, binding, request) == snapshot_before)
        require(observe(parent, repository) == binding)
        if request["mode"] == "verify" and result.returncode == 1 and not result.stdout:
            require(commit is None)
            return {"status": "unconfirmed", "git_exit": 1}
        require(result.returncode == 0)
        output = result.stdout.decode("ascii")
        require(re.fullmatch(r"(?:[a-f0-9]{40}\r?\n){1,2}", output))
        values = output.splitlines()
        require(values == refs if request["mode"] == "refs" else commit is not None and values == [request["oid"]])
        return values


def main():
    try:
        require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
        raw = sys.stdin.buffer.read(65537)
        require(len(raw) <= 65536)
        row = json.loads(raw)
        require(set(row) == {"binding", "request"})
        print(json.dumps(read(Path.cwd(), row["binding"], row["request"])))
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    sys.exit(main())
