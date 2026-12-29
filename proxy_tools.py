"Managed, stdlib-only launchers and per-process HTTP-to-SOCKS5 bridge."
from __future__ import annotations

from contextlib import contextmanager
import argparse
import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from core_identity import emit_identity, read_identity, version_text

from setup_external_updates import (
    advisory,
    cache_fresh,
    get_routerai_status,
    installed_routerai_catalog_observed_at,
    load_cache,
    routerai_status_advisory,
)
from setup_inventory import (
    ExecutableInstance, ExternalCliInventory, ExternalCliSpec, command_paths, external_cli_inventory,
    guarded_opencode_origin, guarded_opencode_target,
)
from setup_lib import data_root, run

SOCKS_HOST, SOCKS_PORT = "127.0.0.1", 1080


def socks_address() -> tuple[str, int]:
    return (
        os.environ.get("AGENT_TOOLCHAIN_SOCKS_HOST", SOCKS_HOST),
        int(os.environ.get("AGENT_TOOLCHAIN_SOCKS_PORT", str(SOCKS_PORT))),
    )


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    while size:
        chunk = sock.recv(size)
        if not chunk:
            raise ConnectionError("SOCKS5 connection closed during handshake")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def socks5_preflight(host: str = SOCKS_HOST, port: int = SOCKS_PORT, timeout: float = 1.5) -> None:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(b"\x05\x01\x00")
        if _recv_exact(sock, 2) != b"\x05\x00":
            raise ConnectionError("SOCKS5 proxy rejected no-auth handshake")


def _socks_connect(host: str, port: int, timeout: float = 5.0) -> socket.socket:
    sock = socket.create_connection(socks_address(), timeout=timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        if _recv_exact(sock, 2) != b"\x05\x00":
            raise ConnectionError("SOCKS5 authentication failed")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address and address.version == 4:
            destination = b"\x01" + address.packed
        elif address and address.version == 6:
            destination = b"\x04" + address.packed
        else:
            encoded = host.encode("idna")
            if len(encoded) > 255:
                raise ValueError("SOCKS5 hostname is too long")
            destination = b"\x03" + bytes([len(encoded)]) + encoded
        request = b"\x05\x01\x00" + destination + port.to_bytes(2, "big")
        sock.sendall(request)
        head = _recv_exact(sock, 4)
        if head[1] != 0:
            raise ConnectionError(f"SOCKS5 CONNECT failed: {head[1]}")
        atyp = head[3]
        if atyp == 1:
            size = 4
        elif atyp == 3:
            size = _recv_exact(sock, 1)[0]
        elif atyp == 4:
            size = 16
        else:
            raise ConnectionError("invalid SOCKS5 address type")
        _recv_exact(sock, size)
        _recv_exact(sock, 2)
        sock.settimeout(None)
        return sock
    except Exception:
        sock.close()
        raise


def _relay(left: socket.socket, right: socket.socket) -> None:
    sockets = [left, right]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], None)
            if not readable:
                continue
            for source in readable:
                data = source.recv(64 * 1024)
                if not data:
                    return
                (right if source is left else left).sendall(data)
    finally:
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(10)
        header = b""
        while b"\r\n\r\n" not in header and len(header) <= 64 * 1024:
            part = self.request.recv(4096)
            if not part:
                return
            header += part
        if b"\r\n\r\n" not in header:
            return
        raw, body = header.split(b"\r\n\r\n", 1)
        lines = raw.split(b"\r\n")
        first = lines[0].decode("latin1").split(" ", 2)
        if len(first) != 3:
            return
        method, target, version = first
        content_length = 0
        for line in lines[1:]:
            if line.lower().startswith(b"content-length:"):
                try:
                    content_length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    return
        while len(body) < content_length:
            part = self.request.recv(min(64 * 1024, content_length - len(body)))
            if not part:
                return
            body += part
        if method.upper() == "CONNECT":
            host, sep, port_text = target.rpartition(":")
            port = int(port_text) if sep else 443
            upstream = _socks_connect(host, port)
            try:
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if body:
                    upstream.sendall(body)
                _relay(self.request, upstream)
            finally:
                upstream.close()
            return
        from urllib.parse import urlsplit
        parsed = urlsplit(target)
        host = parsed.hostname
        if not host:
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        out = [f"{method} {path} {version}".encode("latin1")]
        for line in lines[1:]:
            if not line.lower().startswith((b"proxy-connection:", b"proxy-authorization:")):
                out.append(line)
        upstream = _socks_connect(host, port)
        try:
            upstream.sendall(b"\r\n".join(out) + b"\r\n\r\n" + body)
            _relay(self.request, upstream)
        finally:
            upstream.close()


class _BridgeServer(socketserver.ThreadingTCPServer):
    def __init__(self, address: tuple[str, int], log: TextIO) -> None:
        super().__init__(address, _ProxyHandler)
        self.log = log
        self.log_lock = threading.Lock()

    def log_error(self, exc: BaseException, client_address: tuple[str, int] | None) -> None:
        try:
            with self.log_lock:
                self.log.write(f"{datetime.now(timezone.utc).isoformat()} client={client_address} bridge error:\n")
                traceback.print_exception(exc, file=self.log)
                self.log.flush()
        except Exception:
            # Never write from the bridge to the interactive child's terminal.
            pass

    def handle_error(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        exc = sys.exc_info()[1]
        if exc is not None and not isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            self.log_error(exc, client_address)


def _bridge_log_path() -> Path:
    return data_root() / "log" / "proxy-tools.log"


class HttpSocksBridge:
    def __init__(self) -> None:
        log_path = _bridge_log_path()
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if os.name != "nt" and stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            os.close(fd)
            raise PermissionError(f"proxy bridge log is not private: {log_path}")
        self.log = os.fdopen(fd, "a", encoding="utf-8")
        try:
            self.server = _BridgeServer(("127.0.0.1", 0), self.log)
        except Exception:
            self.log.close()
            raise
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self._serve, name="proxy-tools-bridge", daemon=True)

    def _serve(self) -> None:
        try:
            self.server.serve_forever()
        except Exception as exc:
            self.server.log_error(exc, None)

    @property
    def address(self) -> tuple[str, int]:
        return self.server.server_address

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.log.close()


def _show_routerai_status() -> None:
    repo_root = Path(__file__).resolve().parent
    try:
        status, meta = get_routerai_status()
        installed = installed_routerai_catalog_observed_at(repo_root)
        for line in routerai_status_advisory(
            status,
            installed_observed_at=installed,
            meta=meta,
        ):
            print(line, file=sys.stderr)
    except Exception:
        # Price-status observability must never turn into a launch dependency.
        print(
            "RouterAI: состояние актуальности цен проверить не удалось; запуск продолжается.",
            file=sys.stderr,
        )


def _opencode_launch_args(version: str | None, argv: list[str]) -> tuple[list[str], bool]:
    """Keep the V2 interactive server inside the lifetime of our proxy.

    Command names and root value flags follow OpenCode v2.4.2 commands.ts.
    Subcommands and explicitly selected servers retain their own semantics.
    """
    if not isinstance(version, str) or re.match(r"^(?:opencode\s+)?v?2\.\d+\.\d+\b", version.strip()) is None:
        return argv, False
    commands = {
        "upgrade", "update", "uninstall", "acp", "api", "debug", "auth", "mcp",
        "plugin", "models", "stats", "mini", "run", "session", "service",
        "reload", "pair", "serve", "login", "machine",
    }
    value_flags = {"--session", "-s", "--prompt"}
    index = 0
    explicit_standalone = False
    directory_seen = False
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg in {"--help", "-h", "--version", "-v"}:
            return argv, False
        if arg in {"--standalone", "--standalone=true"}:
            explicit_standalone = True
        elif arg in {"--server", "--no-standalone"} or arg.startswith(("--server=", "--standalone=")):
            # A different server may own the session ID shown at exit.
            return argv, False
        if arg in value_flags:
            index += 2
            continue
        if not arg.startswith("-") and not directory_seen:
            if arg in commands:
                return argv, False
            directory_seen = True
        index += 1
    return (argv if explicit_standalone else ["--standalone", *argv]), True


def _codex_launch_args(argv: list[str]) -> list[str]:
    """Keep the interactive Codex server inside the lifetime of our proxy."""
    subcommands = {
        "agents", "exec", "e", "review", "login", "logout", "mcp", "plugin",
        "app-server", "remote-control", "completion", "update", "doctor",
        "sandbox", "debug", "apply", "a", "resume", "queue", "archive",
        "delete", "migrate-rollouts", "unarchive", "fork", "cloud", "features",
        "help", "exec-server",
    }
    value_flags = {
        "-c", "--config", "-i", "--image", "-m", "--model", "--local-provider",
        "-p", "--profile", "-s", "--sandbox", "-C", "--cd", "--add-dir",
        "-a", "--ask-for-approval", "--remote-auth-token-env",
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg in {"--no-daemon", "--remote", "-h", "--help", "-V", "--version"} or arg.startswith("--remote="):
            return argv
        if arg in value_flags:
            index += 2
            continue
        if not arg.startswith("-"):
            if arg in subcommands:
                return argv
            break
        index += 1
    return ["--no-daemon", *argv]


def _guarded_args(argv: list[str], version: str) -> tuple[list[str], bool]:
    if argv in (["--version"], ["-v"], ["--help"], ["-h"]):
        return argv, False
    if not re.fullmatch(r"(?:opencode\s+)?v?2\.\d+\.\d+(?:[-+][\w.+-]+)?", version):
        raise ValueError("для этой версии OpenCode отдельный сервер не подтверждён")
    options = argv[:argv.index("--")] if "--" in argv else argv
    for index, arg in enumerate(options):
        flag = arg.partition("=")[0]
        if flag in {"--server", "--attach", "--remote", "--no-standalone"} or (
            flag == "--standalone" and arg not in {"--standalone", "--standalone=true"}
        ):
            raise ValueError("нельзя подтвердить прокси для выбранного сервера")
        if arg == "--standalone" and options[index + 1:index + 2] in (["false"], ["0"]):
            raise ValueError("отключение отдельного сервера запрещено")
    # Only ordinary local sessions and commands with the V2 private-server
    # contract may run. Command names in a prompt are data, not subcommands.
    i = 0
    interactive = True
    explicit = False
    while i < len(options):
        arg = options[i]
        if arg in {"--standalone", "--standalone=true"}:
            explicit = True
        if arg in {"--session", "-s", "--prompt"}:
            i += 2
            continue
        if not arg.startswith("-"):
            if arg in {"api", "auth", "login", "mini", "models", "run", "session", "stats"}:
                interactive = False
            elif arg in {"acp", "debug", "machine", "mcp", "pair", "plugin", "reload", "serve",
                         "service", "uninstall", "update", "upgrade"} or not Path(arg).is_dir():
                raise ValueError("для этой команды отдельный сервер не подтверждён")
            break
        i += 1
    args = argv if explicit else ["--standalone", *argv]
    return args, interactive


def _launch_with_proxy(command: str, argv: list[str], env: dict[str, str], guarded: bool,
                       inventory: ExternalCliInventory | None, legacy_origin: Path | None = None) -> int:
    spec = ExternalCliSpec(command, command.title())
    if guarded:
        try:
            if legacy_origin is None:
                path, executable = guarded_opencode_target()
            else:
                path, executable = guarded_opencode_origin(legacy_origin)
            probe = run([*executable, "--version"], env=env, timeout=10)
            if probe.returncode:
                raise ValueError("не удалось проверить версию OpenCode")
            version = (probe.stdout or probe.stderr).strip()
            child_args, interactive = _guarded_args(argv, version)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"Защита opencode остановила запуск: {exc}", file=sys.stderr)
            return 78
        inventory = external_cli_inventory(spec, instances=[ExecutableInstance(path, version, "unknown", True)])
    else:
        if command == "opencode":
            # The public entrypoint must not re-enter the installed guard (or
            # execute an npm shim) to discover its version. Resolve the same
            # verified original as the bare-command guard.
            verified = True
            try:
                path, executable = guarded_opencode_target(allow_v1=True)
            except (ValueError, OSError) as exc:
                paths = command_paths("opencode")
                if not paths:
                    print("opencode: no executable found", file=sys.stderr)
                    return 127
                from opencode_legacy import _paths, native_entrypoint
                # Compatibility for a single ordinary unmanaged executable.
                # Never downgrade a conflicting or managed/npm installation
                # to a PATH launch after verification has failed.
                path = paths[0]
                normalized = str(path).replace("\\", "/").lower()
                if (len(paths) != 1 or "node_modules" in normalized or
                        (path.parent / "node_modules/@opencode/cli").exists() or
                        (path.parent / "node_modules/opencode-ai").exists() or
                        path == native_entrypoint().resolve() or
                        any(os.path.lexists(p) for p in _paths(path))):
                    print(f"Защита opencode остановила запуск: {exc}", file=sys.stderr)
                    return 78
                executable = [str(path)]
                verified = False
            try:
                probe = run([*executable, "--version"], env=env, timeout=10)
                if verified and probe.returncode != 0:
                    raise ValueError("не удалось проверить версию OpenCode")
                version = (probe.stdout or probe.stderr).strip() if probe.returncode == 0 else None
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                print(f"Защита opencode остановила запуск: {exc}", file=sys.stderr)
                return 78
            inventory = external_cli_inventory(spec, instances=[
                ExecutableInstance(path, version, "unknown", True)
            ])
        elif inventory is None:
            inventory = external_cli_inventory(spec, env=env)
        if not inventory.active:
            print(f"{command}: no executable found", file=sys.stderr)
            return 127
        if command != "opencode":
            executable = [str(inventory.active.canonical_path)]
        interactive = False
        if command == "opencode":
            child_args, interactive = _opencode_launch_args(version, argv)
        else:
            child_args = _codex_launch_args(argv)
    record = load_cache().get("tools", {}).get(command)
    if record and cache_fresh(record):
        message = advisory(inventory, record)
        if message:
            print(message, file=sys.stderr)
    else:
        print(
            f"{command}: update advisory cache missing/stale; run toolchainctl updates refresh",
            file=sys.stderr,
        )

    if command == "opencode" and argv not in (["--version"], ["-v"], ["--help"], ["-h"]):
        from project_profile_launch import for_launch
        try:
            selected = for_launch(env, argv, version, verified=guarded or verified)
            if selected is not env:
                child_args, interactive = _guarded_args(argv, version)
                env = selected
        except (OSError, ValueError) as exc:
            print(f"Профиль OpenCode: {exc}", file=sys.stderr)
            return 78
    _show_routerai_status()
    child = subprocess.Popen([*executable, *child_args], cwd=os.getcwd(), env=env)
    while True:
        try:
            exit_code = child.wait()
            break
        except KeyboardInterrupt:
            if os.name != "nt":
                raise
            # В Windows дочерняя программа получила то же событие. Если она
            # отменила только ввод, сохраняем прокси до её настоящего выхода.
    if interactive and not guarded and exit_code == 0:
        print(
            "Чтобы продолжить через прокси, в строке Continue замените opencode на opencode-proxied. "
            "Сохраните -s и идентификатор сессии из этой строки.",
            file=sys.stderr,
        )
    return exit_code


def _bridge_environment(bridge):
    env = os.environ.copy()
    proxy = f"http://{bridge.address[0]}:{bridge.address[1]}"
    socks_host, socks_port = socks_address()
    env.update({"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "ALL_PROXY": f"socks5://{socks_host}:{socks_port}", "NO_PROXY": "localhost,127.0.0.1,::1"})
    env.update({"http_proxy": proxy, "https_proxy": proxy, "all_proxy": env["ALL_PROXY"], "no_proxy": env["NO_PROXY"]})
    return env


@contextmanager
def project_probe_environment():
    socks5_preflight(*socks_address())
    bridge = HttpSocksBridge()
    bridge.start()
    try:
        yield _bridge_environment(bridge)
    finally:
        bridge.close()


def launch(command: str, argv: list[str], *, guarded: bool = False, legacy_origin: Path | None = None) -> int:
    root = Path(__file__).resolve().parent
    from core_identity import BUNDLED_IDENTITY
    emit_identity(command + "-proxied", read_identity(root, bundled=(root / BUNDLED_IDENTITY).is_file()))
    inventory = None
    if command == "codex":
        inventory = external_cli_inventory(ExternalCliSpec(command, command.title()))
        if not inventory.active:
            print(f"{command}: no executable found", file=sys.stderr)
            return 127
    try:
        socks5_preflight(*socks_address())
    except (OSError, ConnectionError, ValueError) as exc:
        print(f"SOCKS5 preflight failed: {exc}", file=sys.stderr)
        return 78
    try:
        bridge = HttpSocksBridge()
    except OSError as exc:
        print(f"proxy bridge could not start: {exc}", file=sys.stderr)
        return 78
    bridge.start()
    env = _bridge_environment(bridge)
    try:
        return _launch_with_proxy(command, argv, env, guarded, inventory, legacy_origin)
    finally:
        bridge.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("opencode", "codex"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    identity = read_identity(Path(__file__).resolve().parent, bundled=True)
    if args.args == ["--wrapper-version"]:
        print(version_text(args.command + "-proxied", identity))
        return 0
    if args.args == ["--health-json"]:
        print(json.dumps({"tool": args.command + "-proxied", "identity": identity,
                          "scope": "wrapper-runtime", "network_checked": False}, sort_keys=True))
        return 0
    if args.args == ["--health"]:
        print(f"{args.command}-proxied: launch {args.command} through the managed SOCKS5 proxy")
        return 0
    return launch(args.command, args.args)


if __name__ == "__main__":
    raise SystemExit(main())
