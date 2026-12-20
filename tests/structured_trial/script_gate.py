"""Ограниченный учебный адаптер. Разрешены только два встроенных сценария."""
from pathlib import Path
import hashlib
import os
import subprocess
import sys

CODE = {
    "bash": """set -eu
printf 1 >> count
printf '%s\\n' "$@"
while IFS= read -r line; do printf '%s\\n' "$line"; done
printf 'err\\r\\n' >&2
exit 7
""",
    "powershell": """$ErrorActionPreference = 'Stop'
[IO.File]::AppendAllText((Join-Path $PWD 'count'), '1')
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
foreach ($s in $args) { [Console]::Out.Write($s + "\x60n") }
[Console]::Out.Write([Console]::In.ReadToEnd())
[Console]::Error.Write("err\x60r\x60n")
exit 7
""",
}


def main():
    key, program, pinned, script, *args = sys.argv[1:]
    path = Path(script)
    if (path.read_bytes() != CODE[key].encode() or not Path(program).is_absolute()
            or hashlib.sha256(Path(program).read_bytes()).hexdigest() != pinned):
        raise SystemExit(90)
    if key == "bash":
        options = ["--noprofile", "--norc", path.as_posix()]
    else:
        options = ["-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path)]
    # Без второго разбора аргументов оболочкой. Потоки передаются без перекодирования.
    env = {k: v for k, v in os.environ.items() if k.upper() in (
        "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TEMP", "TMP", "LANG", "LOCALAPPDATA", "APPDATA")}
    env.update(PATH=str(Path(program).parent) + os.pathsep + os.defpath,
               POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off")
    return subprocess.run([program, *options, *args], shell=False, env=env, timeout=9).returncode


if __name__ == "__main__":
    sys.exit(main())
