"""Испытательный профиль. Только фиксированные учебные действия в одноразовой среде."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT), str(ROOT / "tests"), str(ROOT / "trial-safe/src"), str(ROOT / "trial-policy/tools")]
from script_gate import CODE
from agent_safe.adapters.exec_adapter import _run
from agent_safe.core.process_spec import checked_path, identity, directory_identity, read_regular, strict_object, validate_spec
from agent_safe.core.rollback import PreparedProcess, PreparedArtifact, digest, encoded
from prepared_process_authorization import CallBinding, create_local_session, AuthorizationError
from setup_inventory import guarded_opencode_target
from setup_project_preview import server
from proxy_tools import project_probe_environment
from run_opencode_v2_permissions import isolated_env
from test_proxy_public_integration import _SocksProbe
from opencode_v2_fixture_task import local_model, CALLS

COORDINATOR = None
PY = Path(sys.executable).resolve()
WITNESS = HERE / "witness.py"
CASES = [(["alpha", "два слова", ""], "строка\n"),
         (["a'b", 'до "да" после', "$HOME", r"C:\folder name" + "\\", '{"x":"два"}'], "a\r\nб\n"),
         (["\n", "a\r\nb", "Ω", "", 'x\\"y', "$7"], 'строка с "кавычками"\n\n')]


def check(value, code):
    if not value:
        raise ValueError(code)


def contents(path):
    return path.read_bytes() if path.is_file() else b""


def expected(args, stdin):
    return digest(json.dumps(args, ensure_ascii=True).encode() + b"\0" + stdin.encode()).encode()


def request(root, args, stdin):
    return dict(program=str(PY), argv=["-I", str(WITNESS), *args], cwd=str(root),
                stdin_utf8=stdin, timeout_seconds=5)


def script_input(key, spec):
    text = WITNESS.read_text(encoding="utf-8") if key == "python" else CODE[key]
    return {k: spec[k] for k in ("cwd", "stdin_utf8", "timeout_seconds")} | {"code": text, "argv": spec["argv"][2:]}


SCRIPTS = ("python", "bash", "powershell")


class Gate:
    """Решение появляется только в обработчике штатного запроса на одно действие."""
    def __init__(self, session, spec, mode):
        self.session, self.spec, self.mode = session, spec, mode
        self.tool = "trial_" + mode if mode in SCRIPTS else "process_spec"
        self.expected_input = script_input(mode, spec) if mode in SCRIPTS else spec
        self.dependencies = [WITNESS]
        if mode in ("powershell", "bash"):
            file = Path(spec["cwd"]).parent / ("sample.ps1" if mode == "powershell" else "sample.sh")
            with file.open("xb") as out:
                out.write(CODE[mode].encode())
            if mode == "powershell":
                interpreter = Path(shutil.which("pwsh")).resolve(strict=True)
            elif os.name == "nt":
                interpreter = Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe"
            else:
                interpreter = Path("/usr/bin/bash").resolve(strict=True)
            driver = HERE / "script_gate.py"
            self.dependencies = [driver, file]
            self.spec = dict(spec, argv=["-I", str(driver), mode, str(interpreter),
                digest(read_regular(interpreter, 64 << 20)), str(file), *spec["argv"][2:]])
        self.lock = threading.Lock()
        self.pending = self.binding = self.resource = self.body = None
        self.replied = threading.Event()
        self.used = self.revoked = False
        self.host, self.execution = create_local_session(
            session_id=session, platform="windows" if os.name == "nt" else "linux",
            acquire=self.acquire, native_check=lambda *_: "deny" if self.revoked else "ask",
            ttl_seconds=30, capacity=1)

    def acquire(self, binding):
        value = self.spec
        check(self.body["input"] == self.expected_input and binding is self.binding, "подмена")
        validate_spec(dict(value, schema_version=1, shell=False), set())
        check(PY == Path(value["program"]) and value["argv"][:2] == ["-I", str(self.dependencies[0])], "программа")
        items = []
        for i, file in enumerate(self.dependencies):
            raw = read_regular(file)
            if self.mode in SCRIPTS and file == self.dependencies[-1]:
                check(raw.decode().replace("\r\n", "\n") == self.body["input"]["code"], "подмена кода")
            items.append(PreparedArtifact("fixture" + str(i), str(file), len(raw), digest(raw),
                                          tuple(identity(checked_path(file)))))
        if len(items) == 2:
            check(digest(read_regular(Path(value["argv"][3]), 64 << 20)) == value["argv"][4], "интерпретатор")
        return PreparedProcess(binding.source_txn_id, binding.attempt_txn_id, "process",
            digest(encoded([self.body, dict(os.environ), "trial-main", digest(read_regular(PY, 64 << 20))])),
            str(PY), tuple(value["argv"]), value["cwd"], value["timeout_seconds"], value["stdin_utf8"],
            tuple(identity(checked_path(PY))), tuple(directory_identity(Path(value["cwd"]))), tuple(items))

    def submit(self, route, body):
        if route == "/prepare":
            with self.lock:
                check(self.pending is None and body.get("name") == self.tool and set(body) == {"name", "input", "session", "message", "id"}
                      and body["input"] == self.expected_input and body["session"] == self.session, "вход")
                check(all(type(body[k]) is str and 0 < len(body[k]) < 256 for k in ("message", "id")), "вызов")
                self.body = body
                self.binding = CallBinding(self.session, body["id"], "20261219-120000-" + secrets.token_hex(4),
                                           "20261219-120001-" + secrets.token_hex(4), "process")
                self.pending = self.execution.request(self.binding)
                check(self.pending.decision == "ASK_USER", "необходим запрос")
                self.resource = "trial-" + self.pending.projection.snapshot_identity.split(":")[1]
                return {"resource": self.resource}
        check(route == "/consume" and body == self.body and self.replied.wait(8), "нет решения")
        with self.lock:
            check(not self.used, "повтор")
            self.used = True
            projection = self.execution.consume(self.pending.continuation, self.binding)
            check(projection == self.pending.projection, "снимок")
            value = self.spec
            result = _run([value["program"], *value["argv"]], Path(value["cwd"]),
                          timeout=value["timeout_seconds"], structured=True, stdin_utf8=value["stdin_utf8"])
            # Квитанция не включает команду и ввод.
            return {k: result[k] for k in ("outcome", "returncode", "stdout", "stderr") if k in result}

    def decision(self, api, route, req):
        check(self.resource and req["action"] == self.tool and req["resources"] == [self.resource]
              and not self.replied.is_set(), "чужой запрос")
        answer = "reject" if self.mode == "reject" else "once"
        if COORDINATOR is not None:
            COORDINATOR.sendall(encoded([self.mode, self.resource]))
            raw = COORDINATOR.recv(512)
            observed = json.loads(raw) if raw else None
            if observed != [self.resource, answer]:
                answer = "reject"
            if self.mode == "swap":
                check(observed and observed[0] != self.resource and observed[1] == "once", "нет подмены")
            if self.mode == "disconnect":
                check(not raw, "нет обрыва")
        api(route + "/permission/" + req["id"] + "/reply", {"decision": answer})
        if answer == "once":
            self.host.approve_once(self.pending.continuation, self.binding,
                                   snapshot_identity=self.pending.projection.snapshot_identity)
            self.revoked = self.mode == "revoke"
        else:
            self.host.cancel(self.pending.continuation)
        self.replied.set()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            prefix = self.server.prefix
            check(self.path.startswith(prefix + "/") and self.server.current is not None, "нет сеанса")
            size = int(self.headers["Content-Length"])
            check(0 < size < 32768, "размер")
            self.connection.settimeout(10)
            value = strict_object(self.rfile.read(size).decode())
            result = self.server.current.submit(self.path[len(prefix):], value)
        except Exception as exc:
            print("Отклонено", type(exc).__name__, getattr(exc, "code", ""), flush=True)
            self.send_error(403)
            return
        data = encoded(result)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def exercise(api, host, root, index, mode):
    args, stdin = CASES[index]
    for name in ("receipt", "count"):
        (root / name).unlink(missing_ok=True)
    spec = request(root, args, stdin)
    if mode in SCRIPTS:
        spec["timeout_seconds"] = 15
    session = api("/api/session", {"agent": "build", "model": {"providerID": "fixture", "id": "fixture"},
                                  "location": {"directory": str(root)}})["data"]["id"]
    route = "/api/session/" + session
    gate = host.current = Gate(session, spec, mode)
    prompts = 0
    try:
        if mode in ("shell", "windows_shell"):
            (root / "input.txt").write_bytes(stdin.encode())
            # Контроль для одной и той же подготовленной строки POSIX. Не исправляем её после ошибки.
            argv = [PY.as_posix(), "-I", WITNESS.as_posix(), *args]
            command = shlex.join(argv) + " < input.txt"
            if mode == "windows_shell":
                # Другой контроль с кавычками PowerShell и командной строкой Windows.
                def literal(word):
                    return "'" + word.replace("'", "''") + "'"
                args_text = subprocess.list2cmdline(["-I", str(WITNESS), *args])
                command = ("Start-Process -Wait -NoNewWindow -FilePath " + literal(str(PY))
                           + " -ArgumentList " + literal(args_text) + " -RedirectStandardInput input.txt")
            CALLS[:] = [("shell", {"command": command})]
        else:
            value = {**spec, "timeout_seconds": 6} if mode == "tamper" else spec
            CALLS[:] = [(gate.tool, gate.expected_input if mode in SCRIPTS else value)]
        api(route + "/prompt", {"text": "Выполни единственное учебное действие."})
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            for req in api(route + "/permission")["data"]:
                prompts += 1
                if mode in ("shell", "windows_shell"):
                    check(req["action"] == "shell" and prompts == 1 and req["resources"] == [command], "неожиданный контрольный запрос")
                    api(route + "/permission/" + req["id"] + "/reply", {"decision": "once"})
                else:
                    gate.decision(api, route, req)
            messages = api(route + "/message?order=asc")["data"]
            if any(m["type"] == "idle" for m in messages):
                break
            time.sleep(.08)
        else:
            raise TimeoutError("нет ответа")
        tools = [p for m in messages if m["type"] == "assistant" for p in m["content"] if p["type"] == "tool"]
        check(len(tools) == 1 and tools[0]["name"] == CALLS[0][0], "число обращений")
        state = tools[0]["state"]
        count = len(contents(root / "count"))
        exact = contents(root / "receipt") == expected(args, stdin)
        if mode in ("bash", "powershell"):
            exact = state["status"] == "completed" and json.loads(
                next(i["text"] for i in state["content"] if "text" in i)) == dict(
                    outcome="exited", returncode=7, stdout="\n".join(args) + "\n" + stdin, stderr="err\r\n")
        print("SPEC", json.dumps(dict(mode=mode, case=index, first=exact, starts=count,
              extra=max(0, count - 1), corrections=0, requests=prompts, human=None,
              completed=state["status"] == "completed")), flush=True)
        if mode == "spec" or mode in SCRIPTS:
            check(exact and count == prompts == 1 and gate.used and state["status"] == "completed", "передача")
            reply = json.loads(next(i["text"] for i in state["content"] if "text" in i))
            check(mode in ("bash", "powershell") or reply == dict(outcome="exited", returncode=7, stdout="выход\n", stderr="ошибка\r\n"), "вывод")
            try:
                gate.execution.consume(gate.pending.continuation, gate.binding)
            except AuthorizationError as exc:
                check(exc.code == "CONTINUATION_CONSUMED", "повтор")
            else:
                raise RuntimeError("повтор разрешён")
        elif mode not in ("shell", "windows_shell"):
            check(count == 0 and not exact and prompts == int(mode != "tamper"), "защита")
            if mode in ("swap", "disconnect"):
                check(not gate.used and gate.replied.is_set(), "отсутствие решения")
            if mode == "revoke":
                check(gate.used, "отзыв не проверен")
        else:
            check(count <= 1, "повтор в контроле")
        check(not api("/api/permission/saved")["data"], "сохранение")
    finally:
        host.current = None
        gate.host.close()
        if len(gate.dependencies) == 2:
            gate.dependencies[1].unlink()
        api(route, method="DELETE")


def main(binary, isolated):
    global COORDINATOR
    check(os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and os.getenv("GITHUB_ACTIONS") == "true",
          "требуется одноразовая среда")
    with tempfile.TemporaryDirectory() as temp, local_model() as provider, ExitStack() as stack:
        if isolated:
            check(not os.access(ROOT, os.W_OK) and not Path(os.environ["TRIAL_OWNER_MARKER"]).exists()
                  and not os.access(binary, os.W_OK), "граница среды")
            COORDINATOR = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
            COORDINATOR.settimeout(20)
            COORDINATOR.connect("/decision/control")
        root = Path(temp).resolve()
        project, home, package = root / "trial project", root / "home", root / "package"
        package.mkdir()
        project.mkdir()
        env = isolated_env(home)
        exe = home / ".opencode/bin" / binary.name
        exe.parent.mkdir(parents=True)
        if isolated:
            # Один файл программы смонтирован для чтения. Точка входа хранится внутри HOME.
            exe.parent.rmdir()
            exe.parent.symlink_to(binary.parent, target_is_directory=True)
            check(exe.samefile(binary), "образ программы")
        else:
            shutil.copy2(binary, exe)
        host = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host.prefix, host.current = "/" + secrets.token_hex(32), None
        socks = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SocksProbe)
        for service in (host, socks):
            stack.enter_context(service)
            threading.Thread(target=service.serve_forever, daemon=True).start()
            stack.callback(service.shutdown)
        env.update(PATH=str(exe.parent) + os.pathsep + env["PATH"], AGENT_TOOLCHAIN_SOCKS_HOST="127.0.0.1",
                   AGENT_TOOLCHAIN_SOCKS_PORT=str(socks.server_address[1]))
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        subprocess.run(["git", "init", "-q", "-b", "fixture"], cwd=project, check=True)
        shutil.copyfile(HERE / "entry.js", package / "entry.js")
        endpoint = "http://127.0.0.1:" + str(host.server_port) + host.prefix
        (package / "binding.js").write_text("export const root = " + json.dumps(str(project))
                                            + "\nexport const endpoint = " + json.dumps(endpoint))
        (package / "package.json").write_text(json.dumps({"name": "agent-toolchain-trial", "private": True,
            "type": "module", "exports": {".": "./entry.js", "./server": "./entry.js"}}))
        config = Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"provider": provider, "permission": {"*": "deny", "shell": "ask",
            "process_spec": "ask", **{"trial_" + s: "ask" for s in SCRIPTS}}}))
        _, command = guarded_opencode_target()
        with project_probe_environment() as proxied:
            overlay = dict(proxied, OPENCODE_CONFIG_CONTENT=json.dumps({"plugins": [{"package": str(package)}],
                "policies": [{"action": "experimental.permission.save", "resource": "*", "effect": "deny"}]}))
            with server(command, project, overlay) as api:
                for index in range(len(CASES)):
                    exercise(api, host, project, index, "spec")
                for mode in SCRIPTS:
                    exercise(api, host, project, 0, mode)
                for mode in ("reject", "revoke", "tamper"):
                    exercise(api, host, project, 0, mode)
                if isolated:
                    for mode in ("swap", "disconnect"):
                        exercise(api, host, project, 0, mode)
                for index in range(len(CASES)):
                    exercise(api, host, project, index, "shell")
                    if os.name == "nt":
                        exercise(api, host, project, index, "windows_shell")
            with server(command, project, proxied) as api:
                from setup_project_preview import layers
                layers(api, False)
                check(not api("/api/permission/saved")["data"], "отключение")
        (project / "count").unlink(missing_ok=True)
        result = _run([str(PY), "-I", str(WITNESS), "timeout"], project, timeout=1, structured=True)
        check(result["outcome"] == "unknown" and contents(project / "count") == b"1", "неизвестный исход")
        print("SPEC неизвестный исход без повтора, отключение проверено", flush=True)


if __name__ == "__main__":
    check(sys.argv[2:] in ([], ["--isolated-trial"]), "вариант запуска")
    main(Path(sys.argv[1]).resolve(), bool(sys.argv[2:]))
