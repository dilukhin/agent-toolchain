"""Проверка настоящего ssh_relay из временной установки на локальном SSH-сервере."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time

import paramiko


class LocalServer(paramiko.ServerInterface):
    def __init__(self, client_key):
        self.client_key = client_key

    def check_auth_publickey(self, username, key):
        if username == "donpedro" and key == self.client_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED


def interrupt(child: subprocess.Popen) -> None:
    if os.name != "nt":
        child.send_signal(signal.SIGINT)
        return
    # Только в отдельном процессе проверки. У команды собственная новая консоль.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(child.pid):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # Наблюдатель подключается после запуска и не меняет реакцию команды.
        if not kernel.SetConsoleCtrlHandler(None, True):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.GenerateConsoleCtrlEvent(signal.CTRL_C_EVENT, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        child.wait(timeout=15)
    finally:
        kernel.FreeConsole()
        kernel.SetConsoleCtrlHandler(None, False)


def probe(target: Path) -> int:
    with tempfile.TemporaryDirectory() as td, socket.socket() as listener:
        root = Path(td)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(20)
        port = listener.getsockname()[1]
        host = paramiko.RSAKey.generate(2048)
        client = paramiko.RSAKey.generate(2048)
        client.write_private_key_file(str(root / "identity"))
        (root / "hosts").write_text(
            f"[127.0.0.1]:{port} {host.get_name()} {host.get_base64()}\n", encoding="ascii"
        )
        env = dict(os.environ, LOCALAPPDATA=td, XDG_STATE_HOME=td, PYTHONUNBUFFERED="1")
        session = root / "ssh_relay" / "sessions" / "console199.json"
        args = [str(target), "daemon", "--name", "console199", "--host", "127.0.0.1",
                "--port", str(port), "--user", "donpedro", "--identity-file", "identity",
                "--known-hosts", "hosts"]
        flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
        with (root / "output").open("wb") as stream:
            child = subprocess.Popen(args, cwd=root, env=env, stdin=subprocess.PIPE, stdout=stream,
                                     stderr=subprocess.STDOUT, creationflags=flags)
            try:
                conn, _ = listener.accept()
                with conn, paramiko.Transport(conn) as server:
                    server.add_server_key(host)
                    server.start_server(server=LocalServer(client))
                    deadline = time.monotonic() + 15
                    while b"stop --name console199" not in (root / "output").read_bytes():
                        if child.poll() is not None or time.monotonic() >= deadline:
                            raise AssertionError("Демон не сообщил о готовности")
                        time.sleep(0.05)
                    relay_port = json.loads(session.read_text(encoding="utf-8"))["daemon_port"]
                    interrupt(child)
                    child.wait(timeout=15)
            finally:
                child.stdin.close()
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
        output = (root / "output").read_text(encoding="utf-8", errors="replace")
        if output.count("Получен Ctrl+C") != 1 or session.exists():
            raise AssertionError("Не подтверждена штатная остановка и очистка сессии")
        with socket.socket() as check:
            check.settimeout(2)
            if check.connect_ex(("127.0.0.1", relay_port)) == 0:
                raise AssertionError("Порт остался открыт")
        return child.returncode


if __name__ == "__main__":
    direct, public = (probe(Path(arg).resolve()) for arg in sys.argv[1:])
    if direct != 0 or public != direct:
        raise AssertionError(f"Коды после Ctrl+C: исходная команда {direct}, установленная {public}")
    print("PASS ssh_relay daemon: Ctrl+C, код 0, порт закрыт, файл сессии удалён")
