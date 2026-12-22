"""The name server that shows which names a miner asks for."""

import importlib.util
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path

import pytest

FILE = Path(__file__).resolve().parents[1] / "live/names.py"
spec = importlib.util.spec_from_file_location("names", FILE)
names = importlib.util.module_from_spec(spec)
spec.loader.exec_module(names)


def question(name: bytes, kind=1, number=0x1234, flags=0x0100) -> bytes:
    labels = b"".join(bytes([len(part)]) + part for part in name.split(b"."))
    head = struct.pack(">6H", number, flags, 1, 0, 0, 0)
    return head + labels + b"\0" + struct.pack(">2H", kind, 1)


def test_every_name_is_unknown():
    asked = question(b"fee.pool.example")
    name, answer = names.reply(asked)
    assert name == "fee.pool.example"
    number, flags, *counts = struct.unpack(">6H", answer[:12])
    assert number == 0x1234
    assert flags & 0x8000  # it is an answer
    assert flags & 0x000F == 3  # no such name
    assert counts == [1, 0, 0, 0]
    assert answer[12:] == asked[12:]


def test_what_follows_the_question_is_not_sent_back():
    asked = question(b"a.example")
    assert names.reply(asked + b"\0\0\x29\x05\xc0")[1][12:] == asked[12:]


def test_different_names_look_different():
    head, tail = question(b"a.b")[:12], b"\0\0\1\0\1"
    assert names.reply(head + b"\1a\1b" + tail)[0] == "a.b"
    assert names.reply(head + b"\3a.b" + tail)[0] == r"a\046b"
    assert names.reply(head + b"\5a\\046" + tail)[0] == r"a\092046"


def test_the_root_of_all_names():
    asked = question(b"a")[:12] + b"\0\0\2\0\1"
    name, answer = names.reply(asked)
    assert name == "." and answer[12:] == asked[12:]


def test_a_name_cannot_write_to_the_terminal():
    name, _ = names.reply(question(b"a\x1b[2J\nb c\xff.example"))
    assert name == r"a\027[2J\010b\032c\255.example"


@pytest.mark.parametrize(
    "packet",
    [
        b"",
        b"\x12",
        question(b"a.example")[:12],  # no name
        question(b"a.example")[:15],  # half a name
        question(b"a.example")[:-1],  # half a type
        question(b"a.example")[:12] + b"\xc0\x0c\0\1\0\1",  # points to itself
        question(b"a.example")[:12] + b"\x3f" + b"a" * 20,  # says more than there is
        question(b".".join([b"a" * 60] * 5)),  # longer than names can be
        question(b"a.example", flags=0x8180),  # an answer: two servers could go on
        question(b"a.example")[:4] + b"\0\0" + question(b"a.example")[6:],
        question(b"a.example")[:12] + b"\x05" * 4084,  # labels without an end
    ],
)
def test_what_is_no_question_gets_no_answer(packet):
    assert names.reply(packet) is None


def test_each_name_is_logged_once_and_the_log_ends(capsys):
    told = set()
    for name in ["a", "b", "a", "A"]:
        names.note(name, told)
    assert [line.split()[-1] for line in capsys.readouterr().out.splitlines()] == [
        "a",
        "b",
    ]
    for n in range(names.MOST + 10):
        names.note(f"x{n}", told)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == names.MOST - 2 + 1
    assert "no more" in lines[-1]


INSIDE = """
ip link set lo up
mount --bind /dev/null /etc/resolv.conf
printf 'hosts: files dns\\n' > "$1"; mount --bind "$1" /etc/nsswitch.conf
"$2" -I - < "$3" & server=$!
sleep 1
printf 'junk' > /dev/udp/127.0.0.1/53
timeout 20 getent ahosts fee.pool.example; echo "status $?"
kill $server
"""


def test_a_program_in_a_private_network_is_heard(tmp_path):
    """As in the sandbox: no /etc/resolv.conf, only loopback, the program from stdin."""
    unshare = ["unshare", "--map-root-user", "--net", "--mount"]
    tools = all(map(shutil.which, ("unshare", "ip", "getent", "bash")))
    if not tools or subprocess.run([*unshare, "true"], capture_output=True).returncode:
        pytest.skip("no private network without root here")
    done = subprocess.run(
        [*unshare, "bash", "-c", INSIDE, "-", tmp_path / "ns", sys.executable, FILE],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "status 2" in done.stdout, done.stderr  # getent: not found
    assert "fee.pool.example" in done.stdout


def test_it_goes_on_after_a_bad_packet():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as miner:
            miner.settimeout(5)
            miner.connect(server.getsockname())
            told = set()
            miner.send(b"junk")
            names.answer_one(server, told)
            miner.send(question(b"a.example"))
            names.answer_one(server, told)
            assert miner.recv(512)[:2] == b"\x12\x34"
    assert told == {"a.example"}
