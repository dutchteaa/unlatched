"""The DNS server of the sandbox. Runs in a container, so it can't import the rest of unlatched.

Before an app contacts a server, it looks up the name. This writes down every name and always says
that it doesn't exist. The container has no way out, so a name can never reach the internet.
"""

import json
import os
import socket
import struct
from contextlib import suppress

MAX_NAMES = 1000  # the app decides what it asks for, so it must not be able to fill the disk
NO_SUCH_NAME = 0x8183


def read_question(packet: bytes) -> tuple[str, bytes] | None:
    """Return the name in this packet and the question itself, or None if it is broken."""
    labels, place = [], 12  # the first 12 bytes are numbers about the packet
    while place < len(packet) and packet[place]:
        size = packet[place]
        labels.append(packet[place + 1 : place + 1 + size].decode("latin-1"))
        place += size + 1
    end = place + 5  # a zero, and two bytes each for the type and class
    return (".".join(labels), packet[12:end]) if end <= len(packet) else None


def refuse(packet: bytes, question: bytes) -> bytes:
    """Answer that this name doesn't exist. The answer repeats the number and the question."""
    return packet[:2] + struct.pack(">HHHHH", NO_SUCH_NAME, 1, 0, 0, 0) + question


def container_at(address: str) -> str:
    """Ask Docker which container this is. Do it now, because it can be gone in a moment."""
    with suppress(OSError):
        return socket.gethostbyaddr(address)[0]
    return address


class Notes:
    """Writes down every name once for each container, until the list is full."""

    def __init__(self, file, who=container_at):
        self.file, self.who, self.seen = file, who, set()

    def add(self, name: str, address: str) -> None:
        if (name, address) not in self.seen and len(self.seen) < MAX_NAMES:
            self.seen.add((name, address))
            full = len(self.seen) == MAX_NAMES
            entry = {"full": True} if full else {"name": name, "who": self.who(address)}
            self.file.write(json.dumps(entry) + "\n")
            self.file.flush()


def main():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("", 53))
    # Open this last: the file tells the sandbox that we are ready.
    with open(os.environ["UNLATCHED_LOOKUPS"], "a") as file:
        notes = Notes(file)
        while True:
            packet, client = server.recvfrom(4096)
            found = read_question(packet)
            if found:
                name, question = found
                with suppress(OSError):
                    server.sendto(refuse(packet, question), client)
                notes.add(name, client[0])


if __name__ == "__main__":
    main()
