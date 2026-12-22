"""forward without a network: name lookup, exec and sleep are replaced."""

import json
import os
import socket
import types
from pathlib import Path

import pytest

FILE = Path(__file__).resolve().parents[2] / "src/bin/forward"
PROXY = "/usr/lib/systemd/systemd-socket-proxyd"
NOW = 1_800_000_000.0
HOUR = 3600
THREE = ["8.8.8.8", "9.9.9.9", "1.1.1.1"]


@pytest.fixture(scope="module")
def forward():
    module = types.ModuleType("forward")
    exec(compile(FILE.read_text(), FILE, "exec"), module.__dict__)
    return module


# choose


def nowhere(address):
    return False


@pytest.mark.parametrize(
    "address",
    [
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "127.0.0.1",
        "0.0.0.0",
        "100.64.0.1",
        "100.127.255.254",
        "169.254.169.254",
        "224.0.0.1",
        "239.1.2.3",
        "255.255.255.255",
        "2606:4700:4700::1111",
        "::ffff:8.8.8.8",
    ],
)
def test_addresses_that_are_never_used(forward, address):
    assert forward.choose([address], set(), None, nowhere) is None
    assert forward.choose([address, "1.1.1.1"], set(), None, nowhere) == "1.1.1.1"


def test_our_own_addresses_are_never_used(forward):
    assert forward.choose(THREE, set(THREE), None, nowhere) is None
    assert forward.choose(THREE, {"1.1.1.1"}, None, nowhere) == "8.8.8.8"
    assert forward.choose(THREE, set(), None, lambda a: a != "9.9.9.9") == "9.9.9.9"
    assert forward.choose([], set(), None, nowhere) is None


@pytest.mark.parametrize(
    "last, expected",
    [
        (None, "1.1.1.1"),
        ("1.1.1.1", "8.8.8.8"),
        ("8.8.8.8", "9.9.9.9"),
        ("9.9.9.9", "1.1.1.1"),
        ("8.8.4.4", "8.8.8.8"),  # no longer in the answer
        ("nonsense", "1.1.1.1"),
    ],
)
def test_takes_the_one_after_the_last(forward, last, expected):
    assert forward.choose(THREE, set(), last, nowhere) == expected


def test_order_is_by_number(forward):
    assert forward.choose(["100.1.1.1", "20.1.1.1"], set(), None, nowhere) == "20.1.1.1"


def test_is_local(forward, monkeypatch):
    assert forward.is_local("127.0.0.1")
    assert not forward.is_local("1.1.1.1")

    def refuse(self, address):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(socket.socket, "bind", refuse, raising=False)
    assert forward.is_local("1.1.1.1")  # cannot tell


# main


class Stop(Exception):
    pass


class Machine:
    """What `forward pool 2` finds on an installed host; all is well there."""

    def __init__(self, forward, root):
        self.forward = forward
        self.root = root
        self.own = self.file("var/lib/wangcoin/money/own-addresses", "4.4.4.4\n")
        self.permit = self.file("run/wangcoin/permit/2", "mine fake\n")
        self.profile = self.file(
            "opt/wangcoin/profiles/fake/profile.json",
            json.dumps({"name": "fake", "endpoints": {"pool": "pool.test:3360"}}),
        )
        self.endpoint = self.file("opt/wangcoin/endpoints/pool", "pool.test 3360\n")
        self.miner = self.file(
            f"sys/fs/cgroup/wangcoin.slice/wangcoin-miner@{2}.service/cgroup.events",
            "populated 1\nfrozen 0\n",
        )
        self.last = self.file("run/wangcoin-fwd/pool-2", "")
        self.last.unlink()
        os.utime(self.own, (NOW, NOW - HOUR))
        self.answers = THREE
        self.local = set()
        self.asked, self.sleeps, self.ran = [], [], []
        self.before_sleep = {}  # number of the sleep -> what happens during it

    def file(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def resolve(self, host):
        self.asked.append(host)
        if isinstance(self.answers, Exception):
            raise self.answers
        return self.answers

    def execv(self, *call):
        self.ran.append(call)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.before_sleep.get(len(self.sleeps), lambda: None)()
        if len(self.sleeps) == 7:
            raise Stop

    def run(self):
        self.forward.main(
            ["pool", "2"],
            root=self.root,
            resolve=self.resolve,
            is_local=self.local.__contains__,
            execv=self.execv,
            sleep=self.sleep,
            now=lambda: NOW,
        )

    def waits(self, capsys) -> str:
        """Asserts that it neither execs nor ends, and returns the one line it logs."""
        with pytest.raises(Stop):
            self.run()
        assert self.ran == []
        assert self.sleeps == [5, 10, 20, 40, 60, 60, 60]
        out, err = capsys.readouterr()
        assert out == ""
        assert err.count("\n") == 1
        assert err.startswith("forward: pool on card 2: ")
        return err


@pytest.fixture
def machine(forward, tmp_path):
    return Machine(forward, tmp_path)


def call(address):
    return (PROXY, [PROXY, "--exit-idle-time=60", f"{address}:3360"])


def test_execs_the_proxy_with_the_next_address(machine, capsys):
    for address in ("1.1.1.1", "8.8.8.8", "9.9.9.9", "1.1.1.1"):
        machine.run()
        assert machine.ran.pop() == call(address)
    assert machine.asked == ["pool.test"] * 4
    assert machine.sleeps == []
    assert capsys.readouterr() == ("", "")


def test_each_card_has_its_own_last_address(machine):
    machine.file("run/wangcoin-fwd/pool-1", "8.8.8.8\n")
    machine.run()
    assert machine.ran == [call("1.1.1.1")]


def test_a_broken_last_address_does_not_matter(machine):
    machine.last.write_bytes(b"\xff\n")
    machine.run()
    assert machine.ran == [call("1.1.1.1")]


def test_own_and_local_addresses_are_skipped(machine):
    machine.own.write_text("4.4.4.4\n1.1.1.1\n")
    os.utime(machine.own, (NOW, NOW))
    machine.local = {"8.8.8.8"}
    machine.run()
    machine.run()
    assert machine.ran == [call("9.9.9.9")] * 2


def test_no_usable_address(machine, capsys):
    machine.answers = ["10.0.0.1", "4.4.4.4"]
    assert "pool.test" in machine.waits(capsys)


@pytest.mark.parametrize(
    "text",
    ["", "\n", "::1\n", "2606:4700:4700::1111\n", "4.4.4.4\nnonsense\n"]
    + ["127.0.0.1\n", "192.168.1.2\n", "0.0.0.0\n", "224.0.0.1\n"],
)
def test_own_addresses_say_nothing(machine, capsys, text):
    machine.own.write_text(text)
    os.utime(machine.own, (NOW, NOW))
    machine.waits(capsys)
    assert machine.asked == []


def test_own_addresses_missing(machine, capsys):
    machine.own.unlink()
    machine.waits(capsys)
    assert machine.asked == []


@pytest.mark.parametrize("age", [25 * HOUR, -HOUR])  # -: the clock was put back
def test_own_addresses_of_another_day(machine, capsys, age):
    os.utime(machine.own, (NOW, NOW - age))
    machine.waits(capsys)
    assert machine.asked == []


def test_own_addresses_of_the_same_day(machine):
    os.utime(machine.own, (NOW, NOW - 24 * HOUR))
    machine.run()
    assert machine.ran == [call("1.1.1.1")]


@pytest.mark.parametrize(
    "text",
    ["", "test mine\n", "test net pool 3360\n", "mine\n", "mine other\n"]
    + ["mine ../profiles/fake\n", "mine fake x\n"],
)
def test_no_permit_for_this_endpoint(machine, capsys, text):
    machine.permit.write_text(text)
    machine.waits(capsys)
    assert machine.asked == []


def test_no_permit(machine, capsys):
    machine.permit.unlink()
    machine.waits(capsys)
    assert machine.asked == []


@pytest.mark.parametrize(
    "text",
    ['{"endpoints": {"other": "pool.test:3360"}}', '{"endpoints": "a pool"}']
    + ["{}", "[]", '"pool"', "{"],
)
def test_a_profile_without_the_endpoint(machine, capsys, text):
    machine.profile.write_text(text)
    machine.waits(capsys)
    assert machine.asked == []


@pytest.mark.parametrize(
    "text",
    ["", "pool.test\n", "pool.test x\n"]
    + ["pool.test 0\n", "pool.test -1\n", "pool.test 65536\n"],
)
def test_a_broken_endpoint(machine, capsys, text):
    machine.endpoint.write_text(text)
    machine.waits(capsys)
    assert machine.asked == []


@pytest.mark.parametrize(
    "error", [socket.gaierror(-3, "Temporary failure"), UnicodeError("label too long")]
)
def test_a_failing_lookup(machine, capsys, error):
    machine.answers = error
    machine.waits(capsys)


def test_goes_on_when_the_cause_is_gone(machine, capsys):
    machine.answers = socket.gaierror(-3, "Temporary failure in name resolution")
    machine.before_sleep = {
        3: machine.permit.unlink,
        5: lambda: (
            machine.permit.write_text("mine fake\n"),
            setattr(machine, "answers", THREE),
        ),
    }
    machine.run()
    assert machine.sleeps == [5, 10, 20, 40, 60]
    assert machine.ran == [call("1.1.1.1")]
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2  # one per cause
    assert "Temporary failure" in lines[0]


def test_a_proxy_that_cannot_start_is_tried_again(machine, capsys):
    def execv(*call):
        machine.ran.append(call)
        if len(machine.ran) == 1:
            raise FileNotFoundError(2, "No such file or directory", PROXY)

    machine.execv = execv
    machine.run()
    assert machine.sleeps == [5]
    assert machine.ran == [call("1.1.1.1"), call("8.8.8.8")]
    assert capsys.readouterr().err.count("\n") == 1


def test_ends_when_its_miner_is_gone(machine, capsys):
    machine.miner.write_text("populated 0\nfrozen 0\n")
    machine.run()
    machine.miner.unlink()
    machine.run()
    machine.miner.parent.rmdir()
    machine.run()
    assert (machine.asked, machine.sleeps, machine.ran) == ([], [], [])
    assert capsys.readouterr() == ("", "")


def test_ends_when_its_miner_goes_while_it_waits(machine):
    machine.permit.unlink()
    machine.before_sleep = {3: machine.miner.unlink}
    machine.run()
    assert machine.sleeps == [5, 10, 20]
    assert machine.ran == []


def test_goes_on_when_it_cannot_tell_whether_its_miner_is_gone(machine):
    machine.miner.chmod(0)
    machine.run()
    assert machine.ran == [call("1.1.1.1")]


def test_resolve_asks_for_ipv4_only(forward):
    assert forward.resolve("127.0.0.1") == ["127.0.0.1"]
    with pytest.raises(socket.gaierror):
        forward.resolve("::1")


def test_it_can_be_executed():
    assert FILE.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert os.access(FILE, os.X_OK)
