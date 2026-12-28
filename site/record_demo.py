"""Record one real unlatched run on leaky in a clean PTY and write plain text for the demo.

Run on Linux with Docker and unlatched on PATH, from a folder holding only docker-compose.yml and
server.py of leaky (for example /tmp/leaky, so no home folder appears in the text).
Usage: python3 record_demo.py <cols> <y-or-n> <out.txt>
"""

import codecs
import fcntl
import json
import os
import pty
import re
import select
import struct
import sys
import termios
import time

cols, answer, target = int(sys.argv[1]), sys.argv[2], os.path.abspath(sys.argv[3])
if answer not in ("y", "n") or cols < 1:
    raise SystemExit("usage: python3 record_demo.py <cols> <y-or-n> <out.txt>")

env = {
    "PATH": os.environ["PATH"],
    "HOME": os.environ.get("HOME", "/tmp"),
    "PS1": "$ ",
    "PROMPT_COMMAND": "",
    "TERM": "xterm-256color",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "COLUMNS": str(cols),
    "LINES": "28",
    "HISTFILE": "/dev/null",
    "INPUTRC": "/dev/null",
}
t0 = time.monotonic()
out = open(target + ".cast", "w", encoding="utf-8", buffering=1)
out.write(json.dumps({"version": 2, "width": cols, "height": 28}) + "\n")
pid, fd = pty.fork()
if pid == 0:
    os.execvpe("bash", ["bash", "--norc", "--noprofile", "-i"], env)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 28, cols, 0, 0))
dec = codecs.getincrementaldecoder("utf-8")("replace")
seen = bytearray()


def pump_until(pattern, seconds):
    rx, end = re.compile(pattern), time.monotonic() + seconds
    while time.monotonic() < end:
        if select.select([fd], [], [], 0.05)[0]:
            data = os.read(fd, 65536)
            if not data:
                break
            seen.extend(data)
            text = dec.decode(data)
            out.write(
                json.dumps([round(time.monotonic() - t0, 6), "o", text], ensure_ascii=False) + "\n"
            )
            if rx.search(bytes(seen[-16384:])):
                return
    raise SystemExit(f"timeout waiting for {pattern!r}")


pump_until(rb"\$ $", 15)
for ch in "unlatched docker-compose.yml":
    os.write(fd, ch.encode())
    time.sleep(0.03)
os.write(fd, b"\r")
pump_until(rb"\[y/N\]: $", 300)
os.write(fd, answer.encode())
time.sleep(0.2)
os.write(fd, b"\r")
pump_until(rb"\r\n(?:\x1b\[\?2004h)?\$ $", 1800)
out.close()
os.close(fd)

joined = "".join(
    json.loads(line)[2] for line in open(target + ".cast", encoding="utf-8").readlines()[1:]
)
clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", joined).replace("\r", "")
if answer == "n":
    cut = clean.index("[y/N]: ") + len("[y/N]: ")
    clean = clean[cut:]  # Only what happens after the question; starts with the echoed "n".
with open(target, "w", encoding="utf-8", newline="") as f:
    f.write(clean)
