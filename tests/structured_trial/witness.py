"""Только испытательные аргументы и ввод. Не сохраняем сами значения."""
import hashlib
import json
from pathlib import Path
import sys
import time

with Path("count").open("ab") as stream:
    stream.write(b"1")
if sys.argv[1:] == ["timeout"]:
    time.sleep(8)
raw = json.dumps(sys.argv[1:], ensure_ascii=True).encode() + b"\0" + sys.stdin.buffer.read(65537)
Path("receipt").write_text(hashlib.sha256(raw).hexdigest(), encoding="ascii")
sys.stdout.buffer.write("выход\n".encode())
sys.stderr.buffer.write("ошибка\r\n".encode())
sys.exit(7)
