#!/usr/bin/python3 -I
"""Shows which names a miner asks for. For a run that somebody attends.

A miner has no name server: what it may reach is in its /etc/hosts. For any other name
the C library asks 127.0.0.1. There, inside the network of one card, this program answers
"no such name" to everything and prints each name once. It passes no question on. Start
it once the card's miner runs, so that the network exists:

  net="wangcoin-net@$CARD.service"
  sudo systemd-run --pipe --collect -p PrivateNetwork=yes -p "JoinsNamespaceOf=$net" \\
      -p "PartOf=$net" -p RuntimeMaxSec=1h -p DynamicUser=yes \\
      -p CapabilityBoundingSet=CAP_NET_BIND_SERVICE \\
      -p AmbientCapabilities=CAP_NET_BIND_SERVICE \\
      /usr/bin/python3 -I - < tests/live/names.py

It ends with the miner. A program that brings its own name server, or its own way of
asking, is not seen here.
"""

import contextlib
import socket
import struct
import time

MOST = 500  # names, so that nobody can fill the disk


def reply(packet: bytes) -> tuple[str, bytes] | None:
    """The name asked for and the answer; None: this is no question."""
    if len(packet) < 12:
        return None
    number, flags, questions = struct.unpack(">3H", packet[:6])
    if flags & 0x8000 or questions != 1:
        return None
    labels, at = [], 12
    while at < len(packet) and packet[at]:
        size = packet[at]
        if size > 63:  # a pointer, which has no place here
            return None
        labels.append(packet[at + 1 : at + 1 + size])
        at += 1 + size
    end = at + 5  # the final zero, type and class
    if len(packet) < end or at - 12 > 254:
        return None
    name = ".".join(
        "".join(
            chr(c) if 33 <= c <= 126 and c not in b".\\" else f"\\{c:03}" for c in label
        )
        for label in labels
    )
    unknown = flags & 0x0100 | 0x8083  # an answer: no such name
    return name or ".", struct.pack(">6H", number, unknown, 1, 0, 0, 0) + packet[12:end]


def note(name: str, told: set[str]) -> None:
    name = name.lower()
    if name in told or len(told) > MOST:
        return
    told.add(name)
    text = name if len(told) <= MOST else f"more than {MOST} names: no more are shown"
    print(time.strftime("%H:%M:%S"), text, flush=True)


def answer_one(server: socket.socket, told: set[str]) -> None:
    packet, asker = server.recvfrom(4096)
    if found := reply(packet):
        note(found[0], told)
        with contextlib.suppress(OSError):  # whoever asked may be gone
            server.sendto(found[1], asker)


if __name__ == "__main__":
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 53))
        told: set[str] = set()
        while True:
            answer_one(server, told)
