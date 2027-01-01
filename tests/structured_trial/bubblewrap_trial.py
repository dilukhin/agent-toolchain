"""Внешний координатор испытания. Только одноразовая Ubuntu и учебные действия."""
import json
import os
from pathlib import Path
import pwd
import re
import select
import shutil
import socket
import struct
import subprocess as sp
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]


def check(value, step):
    if not value:
        raise RuntimeError(step)


def prepare(directory, binary):
    code = directory / "code"
    code.mkdir()
    for path in [*ROOT.glob("*.py"), ROOT / "config_data.json", *ROOT.glob("tests/*.py"),
                 *ROOT.glob("tests/structured_trial/*.py"), ROOT / "tests/structured_trial/entry.js",
                 *ROOT.glob("trial-safe/src/**/*.py"), *ROOT.glob("trial-policy/tools/*.py")]:
        check(not path.is_symlink() and path.resolve() == path, "ссылка в исходниках")
        target = code / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    shutil.copyfile(binary, directory / "opencode")
    (directory / "opencode").chmod(0o555)
    (directory / "owner").touch(mode=0o600)


class Slot:
    def __init__(self, directory, name, user):
        self.unit = "trial173-" + directory.name + "-" + name + ".service"
        self.group = Path("/sys/fs/cgroup/system.slice") / self.unit
        self.uid = pwd.getpwnam(user).pw_uid
        check(self.uid > 0, "учётная запись")
        self.directory = directory
        self.name = name
        self.endpoint = directory / name
        self.endpoint.mkdir()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self.server.bind(str(self.endpoint / "control"))
        (self.endpoint / "control").chmod(0o666)
        self.server.listen(1)
        self.server.settimeout(.3)
        py = Path(sys.executable).resolve()
        pwsh = Path(shutil.which("pwsh")).resolve()
        args = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                "--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run"]
        for path in ("/bin", "/lib", "/lib64", "/sbin"):
            args += ["--symlink", os.readlink(path), path]
        for path in ("/etc/passwd", "/etc/group", "/etc/ld.so.cache", "/etc/os-release"):
            args += ["--ro-bind", str(Path(path).resolve()), path]
        for folder in (py.parents[1], pwsh.parent):
            if not folder.is_relative_to("/usr"):
                check(folder.is_relative_to("/opt") and len(folder.parts) >= 4, "путь программы")
                args += ["--ro-bind", folder, folder]
        for src, dst in ((directory / "code", "/trial"), (directory / "opencode", "/bin173/opencode"),
                         (self.endpoint, "/decision")):
            args += ["--ro-bind", src, dst]
        env = dict(PATH=f"{pwsh.parent}:/usr/bin:/bin", HOME="/tmp", LANG="C.UTF-8",
                   RUNNER_ENVIRONMENT="github-hosted", GITHUB_ACTIONS="true",
                   TRIAL_OWNER_MARKER=str(directory / "owner"), TRIAL_SLOT=name)
        for key, value in env.items():
            args += ["--setenv", key, value]
        args += ["--chdir", "/tmp", "--", py, "-I", "-B", "/trial/tests/structured_trial/run.py",
                 "/bin173/opencode", "--isolated-trial"]
        self.process = sp.Popen(["sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
            "--unit=" + self.unit, "--uid=" + user, "-p", "KillMode=control-group",
            "-p", "NoNewPrivileges=yes", "-p", "RuntimeMaxSec=200", "-p", "TimeoutStopSec=5",
            *args], stdin=sp.DEVNULL)

    def accept(self):
        deadline = time.monotonic() + 40
        while self.process.poll() is None and time.monotonic() < deadline:
            try:
                self.sock, _ = self.server.accept()
                break
            except socket.timeout:
                continue
        else:
            raise RuntimeError("нет связи")
        self.server.close()
        self.sock.settimeout(45)
        self.pid, uid, _ = struct.unpack("3i", self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        self.pidfd = os.pidfd_open(self.pid)
        check(self.uid == uid and self.member(), "источник")

    def member(self):
        return (not select.select([self.pidfd], [], [], 0)[0]
                and str(self.pid) in (self.group / "cgroup.procs").read_text().split())

    def request(self, mode):
        raw, extra, flags, _ = self.sock.recvmsg(512, socket.CMSG_SPACE(12))
        check(not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) and len(extra) == 1, "границы пакета")
        level, kind, credentials = extra[0]
        check((level, kind) == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS)
              and struct.unpack("3i", credentials)[:2] == (self.pid, self.uid), "отправитель")
        data = json.loads(raw)
        check(self.member() and type(data) is list and len(data) == 2 and data[0] == mode
              and re.fullmatch("trial-[0-9a-f]{64}", data[1]), "запрос")
        return data[1]

    def finish(self):
        check(self.process.wait(timeout=45) == 0, "результат")
        check(not self.group.exists() or not (self.group / "cgroup.procs").read_text().strip(), "потомки")

    def close(self):
        if self.process.poll() is None:
            sp.run(["sudo", "-n", "systemctl", "stop", self.unit], timeout=15, check=True)
            self.process.wait(timeout=10)
        self.server.close()
        if hasattr(self, "sock"):
            self.sock.close()
        if hasattr(self, "pidfd"):
            os.close(self.pidfd)


def compare(directory, user):
    slots = []
    try:
        for name in ("left", "right"):
            slots.append(Slot(directory, name, user))
        for slot in slots:
            slot.accept()
        issued = set()
        for index, mode in enumerate(("spec", "spec", "spec", "python", "bash", "powershell", "reject", "revoke",
                                     "swap", "disconnect")):
            # Ответы только после того, как оба настоящих OpenCode дошли до запроса.
            pair = [(slot, slot.request(mode)) for slot in slots]
            check(pair[0][1] != pair[1][1], "совпали снимки")
            if index == 0:
                for slot in slots:
                    ids = (slot.group / "cgroup.procs").read_text().split()
                    check(any(Path("/proc", pid, "comm").read_text().strip() == "opencode"
                              for pid in ids), "нет OpenCode")
            for slot, resource in pair:
                check(resource not in issued, "повтор")
                issued.add(resource)
                if mode == "disconnect":
                    slot.sock.shutdown(socket.SHUT_WR)
                    continue
                if mode == "swap":
                    # Доставляем подлинный снимок соседа вместо ожидаемого.
                    resource = pair[1 if slot is slots[0] else 0][1]
                decision = "reject" if mode == "reject" else "once"
                slot.sock.sendall(json.dumps([resource, decision]).encode())
        for slot in slots:
            slot.finish()
        print("PAIR173", json.dumps(dict(simultaneous=True, instances=len(slots),
              requests=len(issued), cross_replies=2, disconnects=2, human=None, deployment=False)), flush=True)
    finally:
        for slot in slots:
            slot.close()


def main(binary, mode):
    check(os.getenv("RUNNER_ENVIRONMENT") == "github-hosted" and os.getenv("GITHUB_ACTIONS") == "true"
          and os.getuid() and mode in ("owner", "service"), "только одноразовый стенд")
    user = pwd.getpwuid(os.getuid()).pw_name
    if mode == "service":
        user = "trial173svc"
        sp.run(["sudo", "-n", "useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", user],
               check=True, timeout=15)
    try:
        with tempfile.TemporaryDirectory(prefix="s173", dir="/tmp") as tmp:
            directory = Path(tmp)
            directory.chmod(0o755)
            prepare(directory, binary)
            compare(directory, user)
    finally:
        if mode == "service":
            sp.run(["sudo", "-n", "userdel", user], timeout=15, check=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2])
