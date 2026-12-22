import dataclasses
import json
import os
import re
import resource
import signal
import socket
import subprocess
import sys
import time
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import BOOT, EARLIER_BOOT, GPUS, uuid

from wangcoin import controller
from wangcoin.cards import Hold, miner_unit
from wangcoin.controller import Card, Controller, Facts, Seen, step, used_reason

LETTERS = {minor: letter for letter, minor in sorted(GPUS.values(), key=lambda g: g[1])}
SLOTS = {minor: slot for slot, (_, minor) in GPUS.items()}
SOURCE = Path(controller.__file__).parents[1]
CARD_0, CARD_1 = uuid(LETTERS[0]), uuid(LETTERS[1])
HOUR_START = 1_800_000_000 // 3600 * 3600  # a full hour of the wall clock
IDLE = Seen(None, False, False, None)
PIPES = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}


# step()


def seen(used=None, populated=False, net_active=False, exit_code=None) -> Seen:
    return Seen(used, populated, net_active, exit_code)


def mining_card(since: float = 1000.0) -> Card:
    card = Card(0, "u", idle_since=since - 600)
    assert step(card, IDLE, since, True) == "start"
    return card


def test_ten_minutes():
    c = Card(0, "u")
    assert [step(c, IDLE, t, True) for t in (100, 400, 699)] == [None] * 3
    assert step(c, IDLE, 700, True) == "start"
    assert c.running and c.started_at == 700


def test_use_resets():
    c = Card(0, "u")
    step(c, IDLE, 100, True)
    assert step(c, seen(used="a job"), 650, True) is None and c.idle_since is None
    assert [step(c, IDLE, t, True) for t in (660, 700, 1259)] == [None] * 3
    assert step(c, IDLE, 1260, True) == "start"


def test_used_while_mining_stops_at_once():
    c = mining_card()
    assert step(c, seen(populated=True, net_active=True), 1003, True) is None
    in_use = seen("a job", populated=True, net_active=True)
    assert step(c, in_use, 1006, True) == "stop"
    assert c.asked_stop and c.idle_since is None
    assert step(c, in_use, 1009, True) == "stop"  # again, until it has ended


def test_used_before_its_queued_start_has_run():
    c = mining_card()
    assert step(c, seen("a job"), 1003, True) == "stop"


@pytest.mark.parametrize("populated", [True, None])
def test_not_started_while_populated_or_unknown(populated):
    c = Card(0, "u", idle_since=0)
    assert step(c, seen(populated=populated), 5000, True) != "start"
    assert not c.running


def test_a_miner_nobody_started_is_stopped():
    c = Card(0, "u", idle_since=0)
    assert step(c, seen(populated=True), 5000, True) == "stop"


def test_not_started_without_permission():
    c = Card(0, "u", idle_since=0)
    assert step(c, IDLE, 5000, False) is None
    assert step(c, IDLE, 5003, True) == "start"


def test_requested_restart_keeps_the_idle_time():
    c = mining_card()
    busy = seen(populated=True, net_active=True)
    assert step(c, busy, 1003, False) == "stop" and c.asked_stop
    assert step(c, busy, 1006, True) == "stop"  # the order stands until it has ended
    ended = seen(net_active=True, exit_code=-9)
    assert step(c, ended, 1009, True) is None and not c.running
    assert step(c, seen(net_active=None), 1012, True) is None
    assert step(c, seen(populated=None), 1015, True) is None
    assert step(c, IDLE, 1018, True) == "start"


def test_a_restart_can_follow_in_the_tick_that_sees_the_end():
    c = mining_card()
    step(c, seen(populated=True, net_active=True), 1003, False)
    assert step(c, seen(exit_code=-9), 1006, True) == "start"
    assert c.running and not c.asked_stop


def test_unrequested_exit_waits_ten_minutes_again():
    c = mining_card()
    step(c, seen(populated=True, net_active=True), 5000, True)
    assert step(c, seen(exit_code=1), 5003, True) is None
    assert step(c, IDLE, 5602, True) is None
    assert step(c, IDLE, 5603, True) == "start"
    assert c.fails == 0  # it had run for longer than a minute


def fail(card: Card, code: int, after: float = 3) -> float:
    """Ends a miner that has just started and returns when that was."""
    now = card.started_at + after
    assert step(card, seen(exit_code=code), now, True) is None
    return now


def test_three_fast_failures_block_1800_then_3600_up_to_14400():
    c = mining_card()
    waits = []
    for _ in range(8):
        now = ended = fail(c, 1)
        while step(c, IDLE, now, True) is None:
            now += 1
        waits.append(now - ended)
    assert waits == [600, 600, 1800, 3600, 7200, 14400, 14400, 14400]


def test_an_hour_of_mining_resets_the_failures():
    c = mining_card()
    c.fails = 2
    step(c, seen(populated=True, net_active=True), c.started_at + 3599, True)
    assert c.fails == 2
    step(c, seen(populated=True, net_active=True), c.started_at + 3600, True)
    assert c.fails == 0


def test_a_minute_decides_what_is_fast():
    c = mining_card()
    fail(c, 1, after=59.9)
    assert c.fails == 1
    d = mining_card()
    fail(d, 1, after=60)
    assert d.fails == 0


@pytest.mark.parametrize("code", [75, 76, 77, -9])  # -9: somebody evicted it
def test_refusals_never_block(code):
    c = mining_card()
    for _ in range(5):
        now = fail(c, code)
        assert c.idle_since == now
        assert step(c, IDLE, now + 600, True) == "start"
    assert c.fails == 0


def test_a_failure_seen_together_with_a_use_is_not_counted():
    c = mining_card()
    assert step(c, seen("a job", exit_code=1), 1003, True) is None
    assert c.fails == 0 and c.idle_since is None


@pytest.mark.parametrize("code", [12, 78, 79, 80, 81, 226, controller.NOT_STARTED])
def test_a_broken_installation_counts_however_long_it_took(code):
    c = mining_card()
    fail(c, code, after=300)
    assert c.fails == 1


def test_a_shorter_idle_time_for_the_live_tests():
    c = Card(0, "u")
    assert step(c, IDLE, 100, True, 20) is None
    assert step(c, IDLE, 119, True, 20) is None
    assert step(c, IDLE, 120, True, 20) == "start"
    assert step(Card(1, "u"), IDLE, 100, True, 0) == "start"


# used_reason()


def gpu(*pids, util=0, temp=40, throttle=0) -> dict:
    fields = {"util": util, "temp": temp, "power": 21.0, "throttle": throttle}
    return {"pids": list(pids), **fields}


def facts(**changed) -> Facts:
    gpus = {uuid(letter): gpu() for letter in LETTERS.values()}
    unused = Facts(
        lock_free=dict.fromkeys(LETTERS, True),
        holds={where: [] for where in ("0", "1", "2", "3", "maintenance")},
        claims=[],
        paused=False,
        dpkg=False,
        sample={"ok": True, "gpus": gpus},
        bad_samples=0,
        sample_why="",
        miner_pids={},
    )
    return dataclasses.replace(unused, **changed)


def used(f: Facts) -> dict[int, str]:
    """The reason for each used card."""
    reasons = {n: used_reason(n, uuid(letter), f) for n, letter in LETTERS.items()}
    return {n: why for n, why in reasons.items() if why is not None}


def on_card(minor: int, *pids) -> dict:
    sample = facts().sample
    sample["gpus"][uuid(LETTERS[minor])] = gpu(*pids)
    return sample


def hold(kind="cgroup", target="/user.slice/gpu-yield-81-ab12.scope", label="") -> Hold:
    name = target.rpartition("/")[2]
    return Hold(Path(f"/holds/{kind}-1"), kind, BOOT, target, label or name)


def held(where, *found: Hold) -> dict:
    return {**facts().holds, str(where): list(found)}


def test_nothing_uses_the_cards():
    assert used(facts()) == {}
    # not looked at, because a miner runs there
    assert used(facts(lock_free={0: True, 1: True, 2: True})) == {}


def test_rule_1_the_lock():
    f = facts(lock_free={0: True, 1: False, 2: True, 3: True})
    assert used(f).keys() == {1}


def test_rule_1_names_the_job_if_it_can():
    f = facts(lock_free={2: False}, holds=held(2, hold()))
    assert used(f) == {2: "job in gpu-yield-81-ab12.scope"}


def test_rule_2_a_process():
    assert used(facts(sample=on_card(3, 71))) == {3: "process 71 uses it"}


def test_rule_2_not_its_own_miner():
    mine = {0: {71, 72}}
    assert used(facts(sample=on_card(0, 71, 72), miner_pids=mine)) == {}
    assert used(facts(sample=on_card(0, 71, 90), miner_pids=mine)).keys() == {0}
    assert used(facts(sample=on_card(1, 71), miner_pids=mine)).keys() == {1}


def test_rule_2_a_card_that_the_sample_does_not_list():
    sample = facts().sample
    del sample["gpus"][CARD_1]
    assert used(facts(sample=sample)).keys() == {1}


def test_rule_3_a_registration():
    assert used(facts(holds=held(1, hold()))) == {1: "job in gpu-yield-81-ab12.scope"}
    assert used(facts(holds=held(1, hold("sticky", "wolf")))) == {1: "held by wolf"}
    assert used(facts(holds=held(1, hold("unreadable", "")))).keys() == {1}


def test_rule_4_a_claim():
    assert used(facts(claims=["other"])).keys() == {0, 1, 2, 3}
    assert "other" in used(facts(claims=["other"]))[0]


def test_rule_4_wolf_reserves_the_cards_it_has_registered():
    wolf = hold("sticky", "wolf")
    two = {**held(1, wolf), "2": [wolf]}
    assert used(facts(claims=["wolf"], holds=two)).keys() == {1, 2}
    # any other claim still reserves all of them
    both = used(facts(claims=["other", "wolf"], holds=two))
    assert both.keys() == {0, 1, 2, 3} and "other" in both[0]
    assert "zebra" in used(facts(claims=["wolf", "zebra"], holds=two))[0]


def test_rule_4_wolf_has_a_minute_to_register():
    early = [facts(claims=["wolf"], wolf_waits_s=s) for s in (0, 59.9, 60, 5000)]
    assert [len(used(f)) for f in early] == [0, 0, 4, 4]
    assert "wolf" in used(early[2])[0]


def test_rule_5_the_pause_file():
    assert used(facts(paused=True)).keys() == {0, 1, 2, 3}


def test_rule_6_a_package_transaction():
    assert used(facts(dpkg=True)).keys() == {0, 1, 2, 3}


def test_rule_7_maintenance():
    assert used(facts(holds=held("maintenance", hold()))).keys() == {0, 1, 2, 3}
    f = facts(bad_samples=1, sample_why="maintenance")
    assert used(f).keys() == {0, 1, 2, 3}


def test_rule_7_two_failed_samples():
    assert used(facts(bad_samples=1, sample_why="nvml: x")) == {}
    two = used(facts(bad_samples=2, sample_why="nvml: x"))
    assert two.keys() == {0, 1, 2, 3} and "nvml: x" in two[0]


def test_unknown_before_the_first_sample():
    assert used(facts(sample=None)).keys() == {0, 1, 2, 3}


# Controller


class Child:
    """What popen returns: a command that ends with `status` unless it `hangs`."""

    def __init__(self, hangs=False, status=0, output="", unkillable=False):
        self.hangs, self.status, self.output = hangs, status, output
        self.unkillable = unkillable
        self.killed = False
        self.stdout = SimpleNamespace(read=self.read, close=lambda: None)

    def read(self):
        # what it has started may still hold the pipe open
        assert not self.killed and self.status >= 0, "this would block"
        return self.output

    def poll(self):
        if self.killed and not self.unkillable:
            return -9
        return None if self.hangs else self.status

    def kill(self):
        self.killed = True


class Machine:
    """conftest's host, and stand-ins for systemd, the journal, the sampler, the alert
    command and both clocks. Nothing here sleeps."""

    def __init__(self, host):
        self.host = host
        self.p = host.paths
        self.state = self.p.state / "state"
        self.now, self.time = 1000.0, HOUR_START + 5.0
        self.units = {}  # name -> what systemctl show prints
        self.pids = {}  # minor -> its miner's processes
        self.calls = []  # "start 2: mine fake", "stop 2: no permit"
        self.commands = []  # every command run
        self.serial = 0  # of the starts
        self.watchdog = []  # the time of each message to systemd's watchdog
        self.hanging = set()  # "systemctl", "journalctl"
        self.failing = set()  # "show", "stop", "start"
        self.lingering = set()  # cards whose network unit outlives the miner
        self.stuck = set()  # cards whose miner cannot be killed
        self.gpus = {uuid(letter): gpu() for letter in LETTERS.values()}
        self.sampler = {}  # arguments for the next samplers' Child
        self.refuses = None  # the sampler's `why`
        self.samplers, self.sampled_at = [], []
        self.alert = {}  # arguments for the next alerts' Child
        self.sent = []  # [time, text] of every alert command
        self.alert_children = []
        self.kernel = [(1, 0, "Linux version")]  # number, time, line
        (self.p.state / "enabled").touch()
        for letter, minor in ((letter, minor) for minor, letter in LETTERS.items()):
            self.residue(minor, f"{uuid(letter)} 600.10 clean")
        self.settings = {
            "claims": str(host.root / "claims"),
            "pause": str(host.root / "pause"),
            "alert": ["host-alert", "wangcoin"],
        }
        self.controller = None

    # files

    def decide(self, profile="fake", until=3 * 3600, **more):
        content = {"profile": profile, "cards": None, "why": "best", "restart": {}}
        content |= {"until": self.time + until, "alerts": [], **more}
        file = self.p.state / "money/decision.json"
        file.write_text(json.dumps(content))

    def residue(self, minor, text=None):
        file = self.state / f"residue/{minor}"
        if text is None:
            return file.read_text() if file.exists() else None
        file.write_text(text + "\n")

    def permit(self, minor):
        file = self.p.run / f"permit/{minor}"
        return file.read_text() if file.exists() else None

    def status(self, minor=None):
        status = json.loads((self.state / "status.json").read_text())
        return status if minor is None else status["cards"][str(minor)]

    def hours(self):
        file = self.state / "hours.jsonl"
        lines = file.read_text().splitlines() if file.exists() else []
        return [json.loads(line) for line in lines]

    # systemd

    def unit(self, name):
        blank = {"Id": name, "ActiveState": "inactive", "Job": "", "InvocationID": ""}
        blank |= {"ExecMainCode": "0", "ExecMainStatus": "0", "Result": "success"}
        return self.units.setdefault(name, blank)

    def miner(self, minor):
        return self.unit(miner_unit(minor))

    def network(self, minor):
        return self.unit(f"wangcoin-net@{minor}.service")

    def populate(self, minor, *pids):
        self.pids[minor] = set(pids)
        folder = self.host.cgroup(f"/wangcoin.slice/{miner_unit(minor)}", bool(pids))
        (folder / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))

    def start(self, minor):
        permit = self.permit(minor)
        self.calls.append(f"start {minor}: {(permit or 'no permit').strip()}")
        unit = self.miner(minor)
        if not (self.p.state / "enabled").exists():
            return  # the unit's condition
        self.serial += 1
        number = self.serial
        unit |= {"ActiveState": "active", "InvocationID": f"{number:032x}"}
        if permit is None:
            return self.ends(minor, 226)  # its sandbox shows the permit
        unit |= {"ExecMainCode": "0", "ExecMainStatus": "0", "Result": "success"}
        self.network(minor)["ActiveState"] = "active"
        self.populate(minor, 100 + number, 200 + number)

    def stop(self, minor):
        self.calls.append(f"stop {minor}: {(self.permit(minor) or 'no permit')}")
        if self.pids.get(minor) and minor not in self.stuck:
            self.ends(minor, "KILL")

    def ends(self, minor, status, result=None):
        """The miner's service ends: with a status, or by a signal."""
        killed = isinstance(status, str)
        code = signal.Signals["SIG" + status].value if killed else status
        unit = self.miner(minor)
        unit |= {"ExecMainCode": "2" if killed else "1", "ExecMainStatus": str(code)}
        unit["ActiveState"] = "inactive" if code == 0 else "failed"
        unit["Result"] = result or ("signal" if killed else "exit-code")
        if code == 0:  # systemd forgets the unit
            del self.units[miner_unit(minor)]
        if minor not in self.lingering:
            self.network(minor)["ActiveState"] = "inactive"
        self.populate(minor)

    def run(self, argv, *, timeout, **_):
        self.commands.append(argv)
        name, verb = argv[0], argv[1]
        assert timeout == 3
        if name in self.hanging:
            self.now += timeout
            self.time += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        if verb in self.failing:
            return SimpleNamespace(returncode=1, stdout="", stderr="refused")
        if name == "journalctl":
            return self.journal(argv)
        units = [word for word in argv if word.endswith(".service")]
        if verb == "show":
            patterns = [word for word in argv if "*" in word]
            units += [x for x in argv if x.endswith(".socket") and "*" not in x]
            for name in self.units:  # a pattern finds only loaded units
                units += [name for p in patterns if fnmatch(name, p)]
            blocks = ("\n".join(map("=".join, self.unit(u).items())) for u in units)
            return SimpleNamespace(returncode=0, stdout="\n\n".join(blocks) + "\n")
        assert "--no-block" in argv
        for unit in units:
            minor = int(re.fullmatch(r"wangcoin-miner@(\d+)\.service", unit)[1])
            {"start": self.start, "stop": self.stop}[verb](minor)
        return SimpleNamespace(returncode=0, stdout="")

    def journal(self, argv):
        """As journalctl -g behaves: 1 without a match, and a cursor if it is anywhere."""
        assert argv[-4:-2] == ("-g", "NVRM: Xid") and "-k" in argv
        option, place = argv[-2:]
        if (option, place) == ("-n", "0"):
            new, cursor = [], len(self.kernel)
        elif option == "--since":
            new = [entry for entry in self.kernel if entry[1] >= int(place[1:])]
            cursor = new[-1][0] if new else None
        elif place.startswith("n="):
            assert option == "--after-cursor"
            new = [entry for entry in self.kernel if entry[0] > int(place[2:])]
            cursor = len(self.kernel)
        else:
            error = "Failed to seek to cursor: Invalid argument\n"
            return SimpleNamespace(returncode=1, stdout="", stderr=error)
        found = [line + "\n" for *_, line in new if "NVRM: Xid" in line]
        out = "".join(found) + (f"-- cursor: n={cursor}\n" if cursor else "")
        return SimpleNamespace(returncode=not found, stdout=out, stderr="")

    def xid(self, line):
        self.kernel.append((len(self.kernel) + 1, self.time, line))

    def popen(self, argv, **_):
        if argv[0].endswith("sampler.py"):
            assert len(argv) == 1 and os.access(argv[0], os.X_OK)
            out = {"ok": True, "gpus": self.gpus}
            if self.refuses:
                out = {"ok": False, "why": self.refuses}
            given = {"status": 3 if self.refuses else 0, "output": json.dumps(out)}
            child = Child(**{**given, **self.sampler})
            self.samplers.append(child)
            self.sampled_at.append(self.now)
        else:
            assert argv[:-1] == self.settings["alert"]
            child = Child(**self.alert)
            self.alert_children.append(child)
            self.sent.append((self.now, argv[-1]))
        return child

    # time

    def begin(self):
        """The controller starts, for the first time or again."""
        self.controller = Controller(
            self.p,
            self.settings,
            lambda *a, **more: self.run(*a, **more),  # tests may replace these two
            lambda *a, **more: self.popen(*a, **more),
            lambda: self.now,
            self.wall,
        )
        self.controller.tick()

    def restart(self):
        """The controller ends, systemd kills the miners, and it starts again."""
        for minor in [minor for minor, pids in self.pids.items() if pids]:
            self.ends(minor, "KILL")
        for permit in (self.p.run / "permit").iterdir():
            permit.unlink()
        self.jump(60)
        self.begin()

    def wall(self):
        return self.time

    def jump(self, seconds):
        self.now += seconds
        self.time += seconds

    def tick(self, count=1, seconds=3):
        for _ in range(count):
            self.jump(seconds)
            self.controller.tick()

    def until_mining(self):
        """Starts the controller and lets ten idle minutes pass."""
        self.begin()
        self.tick()  # the first sample is in: from here on the cards are unused
        self.jump(597)
        self.tick()
        assert all(self.pids.get(n) for n in self.controller.cards), self.calls
        self.calls.clear()


@pytest.fixture
def m(host, monkeypatch):
    machine = Machine(host)
    monkeypatch.delenv("WANGCOIN_TEST_IDLE_S", raising=False)
    # nothing in these tests is a real process
    monkeypatch.setattr(controller, "lives_elsewhere", lambda pid, cgroup: True)
    monkeypatch.setattr(
        controller, "notify", lambda text: machine.watchdog.append((text, machine.now))
    )
    # The profile of these tests counts as one that earns, unless a test says otherwise.
    monkeypatch.setattr(controller, "TEST_PROFILE", "x")
    machine.decide()
    return machine


# Controller: permits and starts


def test_starts_every_free_card_after_ten_minutes(m):
    m.begin()
    m.tick()
    m.jump(594)
    m.tick()
    assert m.calls == []
    assert m.status(0)["doing"] == "waiting" and m.status(0)["idle_s"] == 597
    m.tick()
    assert m.calls == [f"start {n}: mine fake" for n in range(4)]
    assert m.status(0)["doing"] == "mining" and m.status(0)["profile"] == "fake"


def test_the_permit(m):
    m.until_mining()
    assert m.permit(0) == "mine fake\n"
    file = m.p.run / "permit/0"
    assert file.stat().st_mode & 0o777 == 0o644
    assert {f.name for f in file.parent.iterdir()} == {"0", "1", "2", "3"}


def test_the_permit_is_gone_before_the_stop(m):
    m.until_mining()
    m.host.cgroup("/user.slice/job.scope", True)
    m.host.hold(1, target="/user.slice/job.scope")
    m.tick()
    assert m.calls == ["stop 1: no permit"]
    assert m.permit(1) is None and m.permit(0) and m.pids[0]
    assert m.status(1)["doing"] == "used"
    assert m.status(1)["why"] == "job in job.scope"
    m.tick(5)
    assert len(m.calls) == 1  # nothing more to do


def test_all_cards_in_one_command(m):
    m.until_mining()
    (m.host.root / "pause").touch()
    m.commands.clear()
    m.tick()
    verbs = [argv[1] for argv in m.commands if argv[0] == "systemctl"]
    assert verbs == ["show", "stop"] and len(m.calls) == 4


def test_a_job_takes_the_card_ten_more_minutes(m):
    m.until_mining()
    m.host.cgroup("/user.slice/job.scope", True)
    file = m.host.hold(1, target="/user.slice/job.scope")
    m.tick(2)
    m.host.cgroup("/user.slice/job.scope", False)
    m.calls.clear()
    m.tick()
    assert not file.exists()  # the registration of an ended job is removed
    m.tick(199)
    assert m.calls == []
    m.tick()
    assert m.calls == ["start 1: mine fake"]


def test_evicted_by_gpu_yield(m):
    m.until_mining()
    m.ends(2, "KILL")
    with m.host.locked(m.p.state / "cards/2", shared=True):
        m.tick(2)
        assert m.status(2)["doing"] == "used"
        assert m.calls == [] and m.permit(2) is None
    card = m.controller.cards[2]
    assert card.idle_since is None and card.fails == 0
    m.tick()
    assert card.idle_since == m.now


def test_the_lock_is_not_touched_while_a_miner_is_there(m, monkeypatch):
    looked = []

    def free(path):
        if path.name != "sampler":
            looked.append(path.name)
        return True

    monkeypatch.setattr(controller, "lock_is_free", free)
    m.begin()
    assert sorted(looked) == ["0", "1", "2", "3"]
    m.tick()
    m.jump(597)
    m.tick()  # starts all of them
    looked.clear()
    m.ends(3, 1)
    m.tick()
    assert looked == ["3"]


def test_a_lock_taken_while_the_start_is_queued(m):
    m.begin()
    m.tick()
    m.jump(597)
    m.start = lambda minor: m.miner(minor).update(Job="7")
    m.tick()
    assert m.permit(0) and m.status(0)["doing"] == "mining"
    with m.host.locked(m.p.state / "cards/0", shared=True):
        m.tick()
    assert m.permit(0) is None and m.calls == ["stop 0: no permit"]
    assert m.status(1)["doing"] == "waiting" and "start" in m.status(1)["why"]


def test_a_cgroup_that_cannot_be_read_is_a_use(m):
    m.until_mining()
    events = m.p.cgroup / "wangcoin.slice" / miner_unit(0) / "cgroup.events"
    events.chmod(0)
    m.tick()
    events.chmod(0o600)
    assert m.calls == ["stop 0: no permit"] and m.status(0)["doing"] == "used"
    m.tick()
    assert m.controller.cards[0].idle_since == m.now


def test_a_foreign_permit_is_removed_and_its_miner_stopped(m):
    m.begin()
    (m.p.run / "permit/2").write_text("mine other\n")
    (m.p.run / "permit/junk").write_text("x")
    m.tick()
    assert m.permit(2) is None and not (m.p.run / "permit/junk").exists()
    assert m.calls == ["stop 2: no permit"]


@pytest.mark.parametrize("card", [7, 12])
def test_a_foreign_miner_is_stopped_until_that_works(m, card):
    m.begin()
    (m.p.run / f"permit/{card}").write_text("mine other\n")  # a card nobody knows
    m.failing = {"stop"}
    m.tick(3)
    assert m.calls == []
    m.failing = set()
    m.tick(3)
    assert m.calls == [f"stop {card}: no permit"]


def test_a_foreign_permit_on_a_card_about_to_mine(m):
    m.begin()
    m.tick()
    m.jump(597)
    (m.p.run / "permit/0").write_text("mine other\n")
    m.tick()
    assert "stop 0: no permit" in m.calls and m.permit(0) is None
    m.tick()
    assert m.calls[-1] == "start 0: mine fake"


@pytest.mark.parametrize("change", ["other", "gone"])
def test_a_changed_permit_restarts_its_miner(m, change):
    m.until_mining()
    if change == "other":
        (m.p.run / "permit/2").write_text("mine other\n")
    else:
        (m.p.run / "permit/2").unlink()
    m.tick()
    assert m.calls == ["stop 2: no permit"]
    m.tick(2)
    assert m.calls[1:] == ["start 2: mine fake"]


def test_a_profile_change_waits_for_the_old_network(m):
    m.until_mining()
    m.lingering = {0}
    m.decide("better")
    m.tick()
    assert m.calls == [f"stop {n}: no permit" for n in range(4)]
    m.calls.clear()
    m.tick(10)
    assert m.calls == [f"start {n}: mine better" for n in (1, 2, 3)]
    assert m.permit(0) is None and m.network(0)["ActiveState"] == "active"
    m.network(0)["ActiveState"] = "deactivating"
    m.tick()
    assert m.permit(0) is None
    m.network(0)["ActiveState"] = "failed"  # as good as inactive: nothing is left of it
    m.tick()
    assert m.calls[3:] == ["start 0: mine better"]


def test_a_queued_job_of_the_unit_is_waited_for(m):
    m.begin()
    m.miner(1)["Job"] = "4711"
    m.tick()
    m.jump(600)
    m.tick()
    assert m.calls == [f"start {n}: mine fake" for n in (0, 2, 3)]
    m.miner(1)["Job"] = ""
    m.tick()
    assert m.calls[3:] == ["start 1: mine fake"]


def test_a_gpu_without_a_lock_file_is_ignored(m):  # Review Focus 3
    m.host.gpu("0000:c1:00", uuid("e"), 4)
    (m.p.state / "cards/9").touch()  # and a lock file without a GPU
    m.until_mining()
    assert m.controller.cards.keys() == m.pids.keys() == {0, 1, 2, 3}


def test_a_gpu_the_driver_names_later(m):
    """After a boot the driver knows no UUID until something has opened the GPUs."""
    file = m.p.gpus / f"{SLOTS[0]}.0/information"
    text = file.read_text()
    file.write_text(re.sub("GPU-.*", "GPU-????????-????", text))
    m.begin()
    assert m.controller.cards.keys() == {1, 2, 3}
    file.write_text(text)
    m.tick()
    assert m.controller.cards.keys() == {0, 1, 2, 3}
    m.jump(600)
    m.tick()
    assert "start 0: mine fake" in m.calls


def swap(m, *minors):
    """The driver module was loaded again and has numbered the GPUs in another order."""
    for old, new in zip(minors, minors[1:] + minors[:1], strict=True):
        file = m.p.gpus / f"{SLOTS[old]}.0/information"
        text = re.sub("(Device Minor: .*?)[0-9]+", rf"\g<1>{new}", file.read_text())
        file.write_text(text)


@pytest.mark.parametrize("minors", [(0, 1), (3, 0, 2)])
def test_a_driver_that_numbers_the_cards_anew_ends_the_controller(m, minors):
    """Every card would be judged by the processes of another one. systemd starts the
    controller again."""
    m.begin()
    m.tick()
    swap(m, *minors)
    m.refuses = "nvml: x"  # it does not wait for the next good sample
    with pytest.raises(RuntimeError, match="number"):
        m.tick()
    m.refuses = None
    m.restart()
    new = {minor: SLOTS[minor] for minor in range(4)}
    new |= {b: SLOTS[a] for a, b in zip(minors, minors[1:] + minors[:1], strict=True)}
    letters = {minor: GPUS[slot][0] for minor, slot in new.items()}
    found = {minor: card.uuid for minor, card in m.controller.cards.items()}
    assert found == {minor: uuid(letter) for minor, letter in letters.items()}


def test_cards_numbered_anew_before_the_driver_knows_their_names(m):
    m.begin()
    m.tick()
    swap(m, 0, 1)
    for file in m.p.gpus.glob("*/information"):
        file.write_text(re.sub("GPU-.*", "GPU-????????-????", file.read_text()))
    with pytest.raises(RuntimeError, match="number"):
        m.tick()


def test_cards_numbered_anew_while_a_new_card_is_looked_for(m, monkeypatch):
    m.begin()
    m.tick()
    look = m.controller._find_cards
    swap(m, 0, 1)
    with pytest.raises(RuntimeError, match="number"):
        look()


def test_another_card_with_a_known_number(m):
    m.begin()
    m.tick()
    file = m.p.gpus / f"{SLOTS[0]}.0/information"
    file.write_text(file.read_text().replace(CARD_0, uuid("e")))
    with pytest.raises(RuntimeError, match="number"):
        m.tick()


@pytest.mark.parametrize("unknown", [False, True])
def test_a_card_with_a_new_number_that_no_card_had(m, unknown):
    m.begin()
    m.tick()
    if unknown:
        (m.p.state / "cards/7").touch()
        m.restart()
    file = m.p.gpus / f"{SLOTS[0]}.0/information"
    file.write_text(file.read_text().replace("Minor: \t 0", "Minor: \t 7"))
    with pytest.raises(RuntimeError, match="number"):
        m.tick()


def test_a_driver_that_names_no_card_for_a_while(m):
    """As after it was loaded again, until something has opened the GPUs."""
    m.begin()
    m.tick()
    texts = {file: file.read_text() for file in m.p.gpus.glob("*/information")}
    for file, text in texts.items():
        file.write_text(re.sub("GPU-.*", "GPU-????????-????", text))
    m.tick(11)
    for file, text in texts.items():
        file.write_text(text)
    m.tick(11)
    assert m.controller.cards.keys() == {0, 1, 2, 3}


def test_a_pause_file_nobody_can_look_for(m):
    folder = m.host.root / "whisper"
    folder.mkdir(mode=0)
    m.settings["pause"] = str(folder / "pause")
    m.begin()
    m.tick()
    assert m.status(0)["doing"] == "used"
    folder.chmod(0o700)
    m.tick()
    assert m.status(0)["doing"] == "waiting"


def test_the_registrations_are_empty_before_every_start(m):
    left = m.host.hold(0, "sticky", "old", boot=EARLIER_BOOT)
    gone = m.host.hold(0, target="/user.slice/gone.scope")
    m.until_mining()
    assert not left.exists() and not gone.exists()


def test_a_registration_that_cannot_be_removed_reserves_the_card(m):
    m.host.hold(0, target="/user.slice/gone.scope")  # launch would refuse it, too
    (m.p.state / "holds/0").chmod(0o500)
    m.begin()
    m.tick()
    (m.p.state / "holds/0").chmod(0o700)
    assert m.status(0)["doing"] == "used" and m.status(1)["doing"] == "waiting"


def test_switched_off(m):
    m.until_mining()
    (m.p.state / "enabled").unlink()
    m.tick()
    assert len(m.calls) == 4 and not any(m.pids.values())
    assert m.status(0)["doing"] == "off"


def test_without_a_driver_nothing_starts(m):
    m.p.driver.unlink()
    m.begin()
    m.tick()
    m.jump(700)
    m.tick()
    assert m.calls == [] and "driver" in m.status(0)["why"]


def test_a_miner_that_cannot_be_killed(m):
    m.until_mining()
    m.stuck = {0}
    m.host.hold(0, "sticky", "wolf")
    m.tick(4)
    assert m.calls == ["stop 0: no permit"] * 4
    m.miner(0)["ActiveState"] = "failed"  # what systemd says does not matter
    m.tick()
    assert m.calls[4:] == ["stop 0: no permit"] and m.controller.cards[0].running


# Controller: Wolf writes its claim some seconds before it registers its cards


def claim(m, name="wolf"):
    folder = m.host.root / "claims"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"{BOOT}\nhow to release it\n")
    return folder / name


def test_no_miner_starts_before_wolf_has_registered(m):
    m.begin()
    m.tick()
    m.jump(591)
    claim(m)
    m.tick(3)
    assert m.calls == [] and m.status(0)["doing"] == "waiting"
    assert "Wolf" in m.status(0)["why"] and m.status(0)["idle_s"] == 600
    m.host.hold(0, "sticky", "wolf")
    m.host.hold(1, "sticky", "wolf")
    m.tick()
    # the other two were idle all the time and need no ten minutes more
    assert m.calls == ["start 2: mine fake", "start 3: mine fake"]
    assert [m.status(n)["doing"] for n in (0, 1)] == ["used", "used"]


def test_a_start_still_queued_when_wolf_comes(m):
    m.begin()
    m.tick()
    m.jump(597)
    m.start = lambda minor: m.miner(minor).update(Job="7")
    m.tick()
    assert m.permit(0)
    claim(m)
    m.tick()
    assert m.calls == [f"stop {n}: no permit" for n in range(4)]
    assert m.permit(0) is None and m.controller.cards[0].idle_since is not None


def test_running_miners_wait_for_wolfs_registration(m):
    m.until_mining()
    claim(m)
    m.tick(5)
    assert m.calls == [] and m.permit(0) and m.status(0)["doing"] == "mining"
    m.ends(3, 1)
    m.tick()
    assert m.permit(3) is None and m.calls == []
    m.host.hold(0, "sticky", "wolf")  # gpu-yield has stopped that miner
    m.ends(0, "KILL")
    m.tick(100)
    assert m.calls == [] and m.pids[1] and m.pids[2]
    assert [m.status(n)["doing"] for n in (0, 1, 2)] == ["used", "mining", "mining"]


def test_a_run_that_ends_while_wolf_starts_has_no_successor(due):
    claim(due)
    due.ends(0, 10)
    due.tick(3)
    assert due.residue(0) == f"{uuid('c')} 600.10 clean\n"
    assert due.calls == [] and due.permit(0) is None
    due.host.hold(1, "sticky", "wolf")
    due.tick()
    assert due.calls == ["start 0: mine fake"]


def test_wolf_does_not_register_for_a_minute(m):
    m.until_mining()
    file = claim(m)
    m.tick(10)
    m.time += 5000  # the wall clock has no say
    m.decide()
    m.tick(10)  # seen for the first time 57 s ago
    assert m.calls == [] and all(m.pids.values())
    m.tick()
    assert m.calls == [f"stop {n}: no permit" for n in range(4)]
    assert m.status(0)["doing"] == "used" and "wolf" in m.status(0)["why"]
    m.tick(10)
    assert m.controller.cards[0].idle_since is None
    file.unlink()
    m.tick()
    assert m.controller.cards[0].idle_since == m.now  # ten minutes from here


def test_every_claim_of_wolf_has_its_own_minute(m):
    m.until_mining()
    for _ in range(3):
        file = claim(m)
        m.tick(15)
        file.unlink()
        m.tick()
    claim(m)
    m.tick(15)
    hold = m.host.hold(0, "sticky", "wolf")
    m.ends(0, "KILL")
    m.tick()
    hold.unlink()  # and so has a claim that has lost its registration
    m.tick(20)
    assert m.calls == [] and m.pids[1]
    m.tick()
    assert [call[:6] for call in m.calls] == ["stop 1", "stop 2", "stop 3"]


@pytest.mark.parametrize("waited", [0, 15])
def test_any_other_claim_stops_everything_at_once(m, waited):
    m.until_mining()
    claim(m)
    m.tick(waited)
    other = claim(m, "other")
    m.tick()
    assert m.calls == [f"stop {n}: no permit" for n in range(4)]
    assert "other" in m.status(0)["why"]
    m.tick(20)
    other.unlink()  # Wolf's minute went on meanwhile
    m.tick()
    assert m.status(0)["doing"] == "used" and "wolf" in m.status(0)["why"]


@pytest.mark.parametrize(
    "registration",
    [
        ("sticky", "other"),
        ("cgroup", "/x.slice/wolf"),
        ("sticky", "wolf", EARLIER_BOOT),
    ],
)
def test_what_is_no_registration_of_wolf(m, registration):
    m.until_mining()
    m.host.cgroup("/x.slice/wolf", True)
    claim(m)
    m.host.hold(0, *registration)
    m.tick(21)
    assert [m.status(n)["doing"] for n in range(4)] == ["used"] * 4


def test_an_old_registration_of_wolf_that_cannot_be_removed(m):
    m.until_mining()
    m.host.hold(0, "sticky", "wolf", EARLIER_BOOT)
    (m.p.state / "holds/0").chmod(0o500)
    claim(m)
    m.tick(20)
    assert m.calls == ["stop 0: no permit"] and m.pids[1]
    m.tick()
    (m.p.state / "holds/0").chmod(0o700)
    assert len(m.calls) == 4


def test_a_claim_of_wolf_from_an_earlier_boot(m):
    m.begin()
    claim(m).write_text(f"{EARLIER_BOOT}\n")
    m.tick()
    m.jump(600)
    m.tick()
    assert len(m.calls) == 4


# Controller: commands that fail


def test_a_failed_show_changes_nothing(m):
    m.until_mining()
    m.failing = {"show"}
    m.ends(0, 1)
    m.tick(3)
    assert m.calls == [] and m.controller.cards[0].running
    m.host.hold(1, "sticky", "wolf")  # but a card in use is still given back
    m.tick()
    assert m.calls == ["stop 1: no permit"]
    m.failing = set()
    m.tick()
    assert not m.controller.cards[0].running


def test_a_failed_stop_is_sent_again(m):
    m.until_mining()
    m.host.hold(1, "sticky", "wolf")
    m.failing = {"stop"}
    m.tick(3)
    assert m.pids[1]
    m.failing = set()
    m.tick()
    assert m.calls == ["stop 1: no permit"] and not m.pids[1]


def test_when_no_stop_works_for_a_minute_the_controller_ends(m):
    """Then systemd stops the miners, which are bound to it."""
    m.until_mining()
    m.host.hold(1, "sticky", "wolf")
    m.failing = {"stop"}
    m.tick(20)
    with pytest.raises(RuntimeError):
        m.tick()


def test_a_start_that_fails(m):
    m.begin()
    m.tick()
    m.failing = {"start"}
    m.jump(600)
    m.tick()
    assert m.permit(0) == "mine fake\n" and m.status(0)["doing"] == "waiting"
    m.tick()
    assert m.permit(0) is None and m.controller.cards[0].fails == 1
    m.failing = set()
    m.jump(597)
    m.tick()
    assert len(m.calls) == 4


# Controller: samples


def test_how_often_it_samples(m):
    m.begin()
    first = m.now
    m.tick(30)
    assert m.sampled_at == [first, first + 30, first + 60, first + 90]
    m.jump(600)
    m.tick()
    m.sampled_at.clear()
    start = m.now
    m.tick(4)  # a miner runs
    assert m.sampled_at == [start + 3 * n for n in range(1, 5)]


def test_a_job_without_gpu_job_stops_the_miner(m):
    m.until_mining()
    m.gpus[CARD_1] = gpu(4242)
    m.tick(2)
    assert m.calls == ["stop 1: no permit"]
    assert m.status(1)["why"] == "process 4242 uses it"


def test_the_miners_own_processes_do_not_count(m):
    m.until_mining()
    m.gpus[CARD_1] = gpu(*m.pids[1])
    m.tick(3)
    assert m.calls == []


def test_a_child_that_started_after_the_sample_was_asked_for(m):
    m.until_mining()
    m.tick()
    m.gpus[CARD_1] = gpu(4242)
    m.jump(3)
    m.controller.tick()  # asks for the sample that lists 4242
    m.populate(1, *m.pids[1], 4242)
    m.tick(2)
    assert m.calls == []


def test_a_child_that_has_ended_since_the_sample(m, monkeypatch):
    """The memory test forks many short children; none of them is somebody else."""
    monkeypatch.setattr(controller, "lives_elsewhere", lambda pid, _: pid != 4242)
    m.until_mining()
    m.gpus[CARD_1] = gpu(4242)
    m.tick(3)
    assert m.calls == []
    m.gpus[CARD_1] = gpu(4242, 4243)
    m.tick(3)
    assert m.calls == ["stop 1: no permit"]


def test_an_ended_process_was_a_use_if_no_miner_was_there(m, monkeypatch):
    monkeypatch.setattr(controller, "lives_elsewhere", lambda pid, cgroup: False)
    m.gpus[CARD_1] = gpu(4242)
    m.begin()
    m.tick()
    assert m.status(1)["doing"] == "used" and m.status(0)["doing"] == "waiting"


def test_the_pids_of_a_stopped_miner_are_not_somebody_else(m):
    m.until_mining()
    m.gpus[CARD_1] = gpu(*m.pids[1])
    m.tick(2)
    m.decide(restart={"1": 1})
    m.tick()
    m.gpus[CARD_1] = gpu()  # but the last sample still lists them
    m.tick(2)
    assert m.calls == ["stop 1: no permit", "start 1: mine fake"]


def test_a_sampler_that_hangs_is_killed_and_polled(m):
    m.until_mining()
    m.sampler = {"hangs": True, "unkillable": True}
    m.tick()
    child, count = m.samplers[-1], len(m.samplers)
    m.tick()
    assert not child.killed
    m.tick()
    assert child.killed and m.calls == []  # one bad sample changes nothing
    m.tick()
    assert len(m.calls) == 4 and "sample" in m.status(0)["why"]
    m.tick(20)
    assert len(m.samplers) == count  # none beside the stuck one
    m.sampler, child.unkillable = {}, False
    m.tick(2)
    assert len(m.samplers) == count + 1 and m.status(0)["doing"] == "waiting"


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 1, "output": ""},
        {"status": -9},  # killed by somebody else
        {"output": "x"},
        {"output": "[]"},
        {"output": "{}"},
    ],
)
def test_a_sampler_without_an_answer(m, answer):
    m.until_mining()
    m.sampler = answer
    m.tick(2)
    assert m.calls == []
    m.tick()
    assert len(m.calls) == 4
    m.sampler = {}
    m.jump(30)
    m.tick(2)
    assert m.status(0)["doing"] == "waiting"


def test_maintenance_is_seen_at_once(m):
    m.until_mining()
    with m.host.locked(m.p.state / "sampler", shared=True):
        count = len(m.samplers)
        m.tick()
        assert len(m.calls) == 4 and "maintenance" in m.status(0)["why"]
        m.tick(20)
        assert len(m.samplers) == count
    m.tick(2)
    assert m.status(0)["doing"] == "waiting"


# Controller: the memory test


@pytest.fixture
def due(m):
    """All cards of `m` but card 0 are out of the way, and card 0 needs its test."""
    m.residue(0, f"{uuid('c')} 599.00 clean")
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(597)
    m.tick()
    assert m.calls == ["start 0: test residue"]
    m.calls.clear()
    return m


def test_the_memory_test_passes(due):
    assert due.status(0)["doing"] == "waiting" and "memory" in due.status(0)["why"]
    due.tick(10)
    due.ends(0, 10)
    due.tick()
    assert due.residue(0) == f"{uuid('c')} 600.10 clean\n"
    assert due.calls == ["start 0: mine fake"]  # without ten more minutes


def test_the_memory_test_passes_after_wiping(due):
    due.ends(0, 11)
    due.tick()
    assert due.calls == ["start 0: test residue --wipe"]
    assert due.residue(0) == f"{uuid('c')} 599.00 clean\n"
    due.ends(0, 10)
    due.tick()
    assert due.residue(0) == f"{uuid('c')} 600.10 wipe\n"
    assert due.calls[1:] == ["start 0: mine fake"] and due.sent == []


def test_the_memory_test_fails(due):
    due.ends(0, 11)
    due.tick()
    due.ends(0, 11)
    due.tick()
    assert due.residue(0) == f"{uuid('c')} 600.10 failed\n"
    assert due.status(0)["doing"] == "out"
    due.jump(3600)
    due.tick(3)
    assert len(due.calls) == 1 and len(due.sent) == 1 and "card 0" in due.sent[0][1]


def test_the_permit_ends_with_its_run(due, monkeypatch):
    """Even if this tick has no time left for the next start."""
    real = controller.live_claims
    monkeypatch.setattr(controller, "live_claims", lambda *a: due.jump(10) or real(*a))
    due.ends(0, 11)
    due.tick()
    assert due.calls == [] and due.permit(0) is None


def test_a_new_driver_makes_the_test_due_again(due):
    due.ends(0, 11)
    due.tick()
    due.ends(0, 11)
    due.tick()
    due.p.driver.write_text("601.00\n")
    due.tick()
    due.jump(597)
    due.tick()
    assert due.calls[1:] == ["start 0: test residue"]


def test_the_record_of_another_card_does_not_count(m):
    m.residue(1, f"{CARD_0} 600.10 clean")
    m.until_mining()
    assert m.permit(1) == "test residue\n"


def test_an_interrupted_test_is_still_due(due):
    due.ends(0, "KILL")
    due.tick()
    assert due.residue(0) == f"{uuid('c')} 599.00 clean\n"
    assert due.controller.cards[0].fails == 0
    due.jump(597)
    due.tick()
    assert due.calls == ["start 0: test residue"]


def test_a_test_that_cannot_run_alerts_and_waits(due):
    for _ in range(3):
        due.ends(0, 12)
        due.tick()
        due.jump(597)
        due.tick()
    assert len(due.calls) == 2 and len(due.sent) == 1
    due.jump(1200)
    due.tick()
    assert len(due.calls) == 3


def test_a_result_belongs_to_the_run_that_gave_it(due):
    """An old exit status does not pass a test whose start never ran."""
    due.ends(0, 10)
    due.miner(0)["InvocationID"] = ""
    due.tick()
    assert due.residue(0) == f"{uuid('c')} 599.00 clean\n"


def test_no_test_on_a_card_that_would_not_mine(m):
    m.residue(0, "nothing")
    m.decide(cards=[1])
    m.begin()
    m.tick()
    m.jump(700)
    m.tick()
    assert m.calls == ["start 1: mine fake"]
    assert m.status(0)["doing"] == "off"


# Controller: the decision


def bad_decisions(m):
    yield lambda: m.decide(until=0)
    yield lambda: m.decide(until=5 * 3600)
    yield lambda: m.decide(until=float("nan"))
    yield lambda: m.decide(profile="../x")
    yield lambda: m.decide(profile="fake\nmine other")
    yield lambda: m.decide(cards="12")
    yield lambda: m.decide(cards={})
    yield lambda: m.decide(cards=[0.9, 1, 2, 3])
    yield lambda: m.decide(profile=None, why="a decision against all of them")
    file = m.p.state / "money/decision.json"
    yield lambda: file.write_text("{")
    yield lambda: file.write_text("[]")
    yield lambda: file.unlink()


@pytest.mark.parametrize("which", range(12))
def test_without_a_valid_decision_nothing_mines(m, which):  # Review Focus 5
    m.until_mining()
    list(bad_decisions(m))[which]()
    m.tick()
    assert m.calls == [f"stop {n}: no permit" for n in range(4)]
    assert m.status(0)["doing"] == "off" and "decision" in m.status(0)["why"]
    m.calls.clear()
    m.jump(700)
    m.tick(2)
    assert m.calls == []
    m.decide()  # a fresh one is enough
    m.tick()
    assert m.calls == [f"start {n}: mine fake" for n in range(4)]


def test_the_wall_clock_steps(m):  # Review Focus 5
    m.until_mining()
    m.time += 86400
    m.tick()
    assert not any(m.pids.values())
    m.time -= 2 * 86400
    m.tick()
    assert len(m.calls) == 4
    m.decide()
    m.tick()
    assert all(m.pids.values())


def test_no_decision_for_an_hour_alerts_once(m):
    m.decide(until=0)
    m.begin()
    m.jump(3500)
    m.tick(2)
    assert m.sent == []
    m.jump(100)
    m.tick(2)
    m.jump(3600)
    m.tick(2)
    assert len(m.sent) == 1


LEFT = "a live test was left behind"


@pytest.mark.parametrize("decision", ["ended", "missing"])
def test_a_live_test_that_was_left_behind(m, decision):
    """The market job is off then, and nothing else says that mining stands still."""
    (m.p.state / "live-test").touch()
    m.decide(until=60)
    m.begin()
    m.tick(19)
    if decision == "missing":
        (m.p.state / "money/decision.json").unlink()
    m.tick(199)  # 594 s without
    assert m.sent == []
    m.tick(3)
    assert len(m.sent) == 1 and m.sent[0][1].startswith(LEFT)
    m.jump(3 * 3600)
    m.tick(3)
    m.restart()
    m.jump(3600)
    m.tick(3)
    assert len(m.sent) == 1
    # and another one on the same day, so soon that no tick saw the time in between
    os.utime(m.p.state / "live-test", (m.time, m.time))
    m.tick(200)
    assert len(m.sent) == 1
    m.tick(3)
    assert len(m.sent) == 2


def test_a_live_test_that_ends_when_it_would_be_reported(m):
    file = m.p.state / "live-test"
    file.touch()
    m.decide(until=0)
    m.begin()
    m.jump(597)
    real = m.controller._idle_time
    m.controller._idle_time = lambda live: file.unlink() or real(live)
    m.tick()
    assert m.sent == [] and m.controller.queue == []


def test_a_live_test_that_goes_on(m):
    (m.p.state / "live-test").touch()
    m.begin()
    for _ in range(5):
        m.jump(3000)
        m.decide()
        m.tick()
        m.decide(until=0)  # one that it is late to renew
        m.tick(190)
    assert m.sent == []


def test_a_live_test_that_has_ended(m):
    """The market job has its hour for the next decision."""
    (m.p.state / "live-test").touch()
    m.decide(until=0)
    m.begin()
    m.tick(100)
    (m.p.state / "live-test").unlink()
    m.jump(3500)
    m.tick(2)
    assert m.sent == []
    (m.p.state / "live-test").touch()  # and the next live test its ten minutes
    m.tick(100)
    assert m.sent == []


def test_a_live_test_left_behind_while_mining_is_switched_off(m):
    (m.p.state / "live-test").touch()
    m.decide(until=0)
    (m.p.state / "enabled").unlink()
    m.begin()
    m.jump(5000)
    m.tick(3)
    (m.p.state / "enabled").touch()
    m.tick(199)
    assert m.sent == []


def test_only_the_cards_it_names(m):
    m.decide(cards=[2])
    m.begin()
    m.tick()
    m.jump(700)
    m.tick()
    assert m.calls == ["start 2: mine fake"]


def test_a_larger_restart_number_stops_once(m):
    m.decide(restart={"1": 5, "2": 5})
    m.until_mining()
    m.decide(restart={"1": 6, "2": 5})
    m.tick(6)
    assert m.calls == ["stop 1: no permit", "start 1: mine fake"]


# Controller: exit codes


@pytest.mark.parametrize("code", [78, 79, 80, 81, 226])
def test_a_broken_installation_alerts_at_the_third(m, code):
    m.decide(cards=[0])
    m.begin()
    m.tick()
    for n in range(3):
        m.jump(597)
        m.tick()
        assert len(m.calls) == n + 1 and m.sent == []
        m.ends(0, code)
        m.tick()
    m.tick()
    assert len(m.sent) == 1 and "card 0" in m.sent[0][1]
    blocked = m.now - 3
    m.now = blocked + 1799
    m.controller.tick()
    assert len(m.calls) == 3 and "3 times" in m.status(0)["why"]
    m.now = blocked + 1800
    m.controller.tick()
    assert len(m.calls) == 4
    m.ends(0, code)
    m.tick(3)
    assert len(m.sent) == 1


@pytest.mark.parametrize("code", [75, 76, 77])
def test_refusals_change_nothing(m, code):
    m.decide(cards=[0])
    m.begin()
    m.tick()
    for n in range(5):
        m.jump(597)
        m.tick()
        assert len(m.calls) == n + 1
        m.ends(0, code)
        m.tick()
    assert m.sent == []


def test_other_failures_block_without_an_alert(m):
    m.decide(cards=[0])
    m.begin()
    m.tick()
    for _ in range(3):
        m.jump(597)
        m.tick()
        m.ends(0, "SEGV")
        m.tick()
    m.jump(1200)
    m.tick()
    assert len(m.calls) == 3 and m.sent == []


def test_killed_for_memory_is_a_failure_and_evicted_is_not(m):
    m.until_mining()
    m.ends(0, "KILL", result="oom-kill")
    m.ends(1, "KILL")
    m.tick()
    assert [m.controller.cards[n].fails for n in (0, 1)] == [1, 0]


@pytest.mark.parametrize("runs", [True, False])
def test_a_permit_that_vanished_before_the_start(m, runs):
    """Then systemd cannot set up the sandbox, which else is a broken installation. Or
    the start is taken back before that."""
    m.decide(cards=[0])
    m.begin()
    m.tick()
    start = m.start

    def vanishes(minor):
        (m.p.run / f"permit/{minor}").unlink()
        if runs:
            start(minor)

    m.start = vanishes
    for n in range(5):
        m.jump(597)
        m.tick(2)
        assert not runs or m.serial == n + 1
        assert m.miner(0)["ExecMainStatus"] == ("226" if runs else "0")
        assert m.controller.cards[0].fails == 0 and not m.controller.cards[0].running
    assert m.sent == []


def test_a_start_that_the_controller_did_not_ask_for(m):
    """Somebody else's, or the one that systemd has queued after a `systemctl restart`
    of the controller. Without a permit it fails, and that is nobody's fault."""
    m.until_mining()
    m.restart()
    for n in range(5):
        for minor in range(4):
            m.start(minor)
        assert m.miner(0)["ExecMainStatus"] == "226" and m.serial == 4 * (n + 2)
        m.tick()
    m.calls.clear()
    m.jump(588)
    m.tick()
    assert m.calls == [f"start {n}: mine fake" for n in range(4)]
    m.tick()
    assert all(m.pids.values()) and m.sent == []
    assert [card.fails for card in m.controller.cards.values()] == [0] * 4


def test_such_a_start_between_two_of_our_own(m):
    m.decide(cards=[0])
    m.begin()
    m.tick()
    for _ in range(3):
        m.jump(597)
        m.tick()
        m.ends(0, 75)
        m.tick()
        m.start(0)
        m.tick()
    assert m.controller.cards[0].fails == 0 and m.sent == []


def test_ended_with_0(m):
    """Systemd has then forgotten the unit. A miner should not do this."""
    m.until_mining()
    m.ends(0, 0)
    m.tick()
    assert m.controller.cards[0].fails == 1 and not m.controller.cards[0].running


@pytest.mark.parametrize("what", ["net", "socket", "journal", "start", "kept"])
def test_a_start_that_never_ran(m, what):
    """What a miner needs has failed; systemd did not take the start; or the unit still
    shows its run before."""
    if what == "kept":
        m.miner(0).update(
            ActiveState="failed",
            InvocationID="5" * 32,
            ExecMainCode="1",
            ExecMainStatus="10",
        )
    m.residue(0, "none")  # so that a 10 would write a record
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.start = lambda minor: None
    if what == "start":
        m.failing = {"start"}
    m.jump(600)
    m.tick()
    if what == "net":
        m.network(0)["ActiveState"] = "failed"
    if what == "socket":
        m.unit(f"wangcoin-fwd-pool@{0}.socket")["ActiveState"] = "failed"
    if what == "journal":
        m.unit(controller.JOURNAL[1])["ActiveState"] = "failed"
    m.tick()
    assert m.residue(0) == "none\n"
    for _ in range(2):
        m.jump(600)
        m.tick(2)
    m.tick()
    assert m.controller.cards[0].fails == 3
    assert len(m.sent) == 1 and "does not start" in m.sent[0][1]


# Controller: alerts and time


def test_five_alerts_and_a_command_that_hangs(m):  # Review Focus 5
    alerts = [{"key": f"k{n}", "text": f"alert {n}"} for n in range(5)]
    m.alert = {"hangs": True}
    m.decide(alerts=alerts)
    m.begin()
    before = m.now
    m.watchdog.clear()
    m.tick(11)
    assert m.now == before + 33  # no tick waited
    assert m.watchdog == [("WATCHDOG=1", before + 3 * n) for n in range(1, 12)]
    first, second = m.sent[:2]
    assert first[1] == "alert 0" and second[1] == "alert 1" and len(m.sent) == 2
    assert m.alert_children[0].killed and 20 <= second[0] - first[0] <= 27


def test_an_alert_waits_for_the_one_before_it(m):
    m.decide(alerts=[{"key": f"k{n}", "text": f"alert {n}"} for n in range(3)])
    m.begin()
    m.tick(6)
    assert [text for _, text in m.sent] == ["alert 0", "alert 1", "alert 2"]


def test_everything_hangs(m):  # Review Focus 5
    m.until_mining()
    m.alert = m.sampler = {"hangs": True}
    m.hanging = {"systemctl", "journalctl"}
    m.decide(alerts=[{"key": "k", "text": "alert"}], restart={"0": 1})
    m.jump(60)  # the kernel log is due, too
    for _ in range(3):
        before = m.now
        m.watchdog.clear()
        m.controller.tick()
        assert m.now - before <= 13 and len(m.watchdog) == 1
        m.jump(3)


def test_no_command_starts_late_in_a_tick(m, monkeypatch):
    m.until_mining()
    m.jump(60)
    m.host.hold(0, "sticky", "wolf")
    real = controller.live_claims

    def slow(*args):
        m.jump(10)
        return real(*args)

    monkeypatch.setattr(controller, "live_claims", slow)
    m.commands.clear()
    m.tick()
    assert [argv[1] for argv in m.commands] == ["show"]
    monkeypatch.setattr(controller, "live_claims", real)
    m.tick()
    assert m.calls == ["stop 0: no permit"]


@pytest.mark.parametrize("slow,seconds", [("live_claims", 10), ("_write", 2.5)])
def test_a_start_that_did_not_fit_comes_in_the_next_tick(m, monkeypatch, slow, seconds):
    m.begin()
    m.tick()
    real = getattr(controller, slow)
    monkeypatch.setattr(controller, slow, lambda *a: m.jump(seconds) or real(*a))
    m.jump(600)
    m.tick()
    assert m.calls == [] and m.permit(0) is None
    monkeypatch.setattr(controller, slow, real)
    m.tick()
    assert len(m.calls) == 4 and m.controller.cards[0].fails == 0


@pytest.mark.parametrize("used", [9.95, 9.97, 9.99])
def test_a_start_whose_time_ends_between_two_looks_at_the_clock(m, monkeypatch, used):
    m.begin()
    m.tick()

    def clock():
        m.now += 0.02 * (m.permit(3) is not None)
        return m.now

    m.jump(600)
    with monkeypatch.context() as patch:
        real = controller.live_claims
        patch.setattr(controller, "live_claims", lambda *a: m.jump(used) or real(*a))
        patch.setattr(m.controller, "clock", clock)
        m.controller.tick()
    m.tick()
    assert len(m.calls) == 4 and m.controller.cards[0].fails == 0


@pytest.mark.parametrize("alert", [{"status": 1}, {"hangs": True}, "missing"])
def test_a_failed_alert_is_tried_again(m, monkeypatch, alert):
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    real = m.popen

    def missing(argv, **more):
        if argv[0] == "host-alert":
            m.sent.append((m.now, argv[-1]))
            raise FileNotFoundError(argv[0])
        return real(argv, **more)

    if alert == "missing":
        m.popen = missing
    else:
        m.alert = alert
    m.begin()
    m.tick(12)
    m.jump(540)
    m.tick()
    assert len(m.sent) == 1
    m.popen, m.alert = real, {}
    m.jump(60)
    m.tick(2)
    m.jump(3600)
    m.tick(3)
    assert len(m.sent) == 2


def test_the_same_key_once_a_day_also_after_a_restart(m):
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    m.begin()
    m.tick(3)
    m.restart()
    m.tick(3)
    assert len(m.sent) == 1
    m.jump(86000)
    m.decide(alerts=[{"key": "k", "text": "again"}])
    m.tick(3)
    assert len(m.sent) == 1
    m.jump(400)
    m.tick(3)
    assert [text for _, text in m.sent] == ["alert", "again"]


def test_an_alert_that_was_not_sent_survives_a_restart(m):
    m.alert = {"status": 1}
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    m.begin()
    m.tick(2)
    m.decide()
    m.alert = {}
    m.restart()
    m.tick(2)
    assert len(m.sent) == 2


def test_the_queue_holds_twenty(m):
    m.begin()
    for number in range(50):
        m.controller.alert(f"k{number}", "x")
    assert len(json.loads((m.state / "alerts.json").read_text())["queue"]) == 20


def test_the_market_jobs_alerts_leave_room_for_our_own(m):
    m.alert = {"hangs": True, "unkillable": True}
    m.decide(alerts=[{"key": f"k{n}", "text": "x"} for n in range(50)])
    m.begin()
    m.xid(XID)
    m.jump(60)
    m.tick(2)
    queue = json.loads((m.state / "alerts.json").read_text())["queue"]
    assert len(queue) == 11 and "card 3" in queue[-1]["text"]


def test_alerts_that_are_not_alerts_make_the_decision_invalid(m):
    m.decide(alerts=["x"])
    m.begin()
    m.tick()
    assert m.status(0)["doing"] == "off" and m.sent == []


def test_a_tick_that_raises_sends_no_watchdog(m, monkeypatch):
    m.begin()
    m.watchdog.clear()
    monkeypatch.setattr(controller, "dpkg_busy", lambda p: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        m.tick()
    assert m.watchdog == []


# Controller: GPU errors

XID = (
    f"NVRM: Xid (PCI:{SLOTS[3]}): 79, pid=77, name=secret, GPU has fallen off the bus."
)


def test_a_gpu_error_takes_that_card_out(m):
    m.until_mining()
    m.xid("something else")
    m.xid(XID)
    m.jump(60)
    m.tick(2)
    assert m.calls == ["stop 3: no permit"]
    assert {f.name for f in (m.state / "gpu-error").iterdir()} == {"3"}
    assert m.status(3)["doing"] == "out" and "79" in m.status(3)["why"]
    m.xid(XID)
    m.jump(3600)
    m.tick(3)
    assert len(m.sent) == 1 and "card 3" in m.sent[0][1]
    assert "secret" not in m.sent[0][1]


def test_a_gpu_error_lasts_until_it_is_cleared(m):
    m.xid("before")
    m.begin()
    m.xid(XID)
    m.jump(60)
    m.tick(3)
    m.restart()
    m.tick()
    m.jump(700)
    m.tick()
    assert "start 3: mine fake" not in m.calls and len(m.calls) == 3
    (m.state / "gpu-error/3").unlink()  # wangcoin-status --clear-error 3
    m.tick(200)
    assert len(m.calls) == 3
    m.tick()
    assert m.calls[3:] == ["start 3: mine fake"]
    m.xid(XID)  # a new error is a new alert, on the same day, too
    m.jump(60)
    m.tick(3)
    assert len(m.sent) == 2


def test_an_error_while_the_controller_was_down_is_found(m):
    m.begin()
    m.xid(XID)
    m.restart()
    m.tick()
    assert m.status(3)["doing"] == "out"


def test_errors_from_before_the_first_start_do_not_count(m):
    m.xid(XID)
    m.begin()
    m.jump(60)
    m.tick(2)
    assert m.status(3)["doing"] == "waiting"


def xid(number) -> str:
    return f"NVRM: Xid (PCI:{SLOTS[3]}): {number}, pid=77, name=x, Ch 00000008"


@pytest.mark.parametrize("number", [11, 13, 14, 25, 31, 43, 45, 69, 137, 174])
def test_what_a_program_causes_by_itself_is_no_gpu_error(m, number):
    m.until_mining()
    m.xid(xid(number))
    m.jump(60)
    m.tick(3)
    assert m.calls == m.sent == [] and m.status(3)["doing"] == "mining"
    assert not list((m.state / "gpu-error").iterdir())


# the bus: 32, 79, 80; firmware: 37, 62, 119, 120; memory: 48, 63, 64, 94, 95; the
# driver: 38, 44, 66, 67; more than one possible cause: 8, 109; what is to be done: 154;
# not in NVIDIA's list: 0, 1311, 4545
TROUBLE = [
    32,
    79,
    80,
    37,
    62,
    119,
    120,
    48,
    63,
    64,
    94,
    95,
    38,
    44,
    66,
    67,
    8,
    109,
    154,
]


@pytest.mark.parametrize("number", [*TROUBLE, 0, 1311, 4545])
def test_every_other_xid_is_a_gpu_error(m, number):
    m.begin()
    m.xid(xid(number))
    m.jump(60)
    m.tick(2)
    assert m.status(3)["why"] == f"GPU error: Xid {number}" and len(m.sent) == 1


def test_a_gpu_error_among_errors_of_programs(m):
    m.begin()
    for number in (31, 45, 79, 45, 13):
        m.xid(xid(number))
    m.jump(60)
    m.tick(2)
    assert m.status(3)["why"] == "GPU error: Xid 79"


@pytest.mark.parametrize("form", ["{}", "PCI:{}.0", "PCI:{}"])
def test_forms_of_an_xid_line(m, form):
    m.begin()
    m.xid(f"NVRM: Xid ({form.format(SLOTS[0])}): 79, Ch 00000008")
    m.xid("NVRM: Xid (PCI:0000:99:00): 79, a card that is not ours")
    m.jump(60)
    m.tick(2)
    assert {f.name for f in (m.state / "gpu-error").iterdir()} == {"0"}


def test_how_often_it_reads_the_kernel_log(m):
    m.begin()
    m.tick(40)
    logs = [argv for argv in m.commands if argv[0] == "journalctl"]
    assert len(logs) == 3


def test_a_journal_that_fails_for_a_while(m):
    m.begin()
    m.time -= 3600  # the clock is set back, too
    m.xid(XID)
    m.journal = lambda argv: SimpleNamespace(returncode=1, stdout="", stderr="bad")
    m.tick(3, seconds=60)
    del m.journal
    assert m.status(3)["doing"] == "waiting"
    m.jump(60)
    m.tick(2)
    assert m.status(3)["doing"] == "out"


@pytest.mark.parametrize("restart", [False, True])
def test_an_error_after_a_first_read_that_failed(m, restart):
    m.time = HOUR_START + 5.7
    m.hanging = {"journalctl"}
    m.begin()
    m.hanging = set()
    m.kernel.append((2, HOUR_START + 5.8, XID))  # while journalctl hung
    if restart:
        m.restart()
    else:
        m.jump(60)
    m.tick(2)
    assert m.status(3)["doing"] == "out"


def test_a_cleared_error_does_not_come_back_with_a_failed_journal(m):
    m.begin()
    m.xid(XID)
    m.jump(60)
    m.tick()
    m.jump(60)
    m.tick()
    (m.state / "gpu-error/3").unlink()
    m.controller.journal["cursor"] = "damaged"
    m.tick(2, seconds=60)
    assert m.controller.journal["cursor"] is None
    m.xid("something")
    m.tick(2, seconds=60)
    assert m.controller.journal["cursor"] and m.status(3)["doing"] != "out"


def test_a_cursor_the_journal_does_not_know(m):
    m.begin()
    m.controller.journal["cursor"] = "damaged"
    m.xid(XID)
    m.jump(60)
    m.tick()
    m.jump(60)
    m.tick(2)
    assert m.status(3)["doing"] == "out"


# Controller: what `wangcoin-status --free` reads


def test_who_uses_a_card(m):
    """Nobody, if only wangcoin itself keeps a card from mining."""

    def used() -> list:
        return [m.status()["used"][uuid(letter)] for letter in LETTERS.values()]

    m.decide(cards=[0, 1, 2])
    m.begin()
    assert used() == ["not sampled yet"] * 4
    m.tick()
    assert used() == [None] * 4  # waiting, or off
    m.jump(597)
    m.tick(2)
    assert m.status(0)["doing"] == "mining" and used() == [None] * 4
    m.xid(f"NVRM: Xid (PCI:{SLOTS[1]}): 79, pid=1, GPU has fallen off the bus.")
    m.gpus[uuid(LETTERS[2])] = gpu(71)
    m.jump(60)
    m.tick(3)
    assert m.status(1)["doing"] == "out"
    assert used() == [None, None, "process 71 uses it", None]
    m.host.hold(1, "sticky", "wolf")  # wangcoin-status sees that by itself
    m.tick()
    assert used() == [None, None, "process 71 uses it", None]


def test_what_wangcoin_status_sees_by_itself(m):
    """It can tell a pause or its own job from the work of others; that is not done here."""
    pause = "/user.slice/app.slice/wangcoin-pause-a.17.service"
    m.until_mining()
    m.host.cgroup(pause, True)
    m.host.hold(0, target=pause)
    m.stop(0)
    with m.host.locked(m.p.state / "cards/0", shared=True):
        m.tick(2)
        assert m.status(0)["doing"] == "used"
        assert m.status(0)["why"] == "job in wangcoin-pause-a.17.service"
        assert m.status()["used"][CARD_0] is None
        for file in (m.p.state / "holds/0").iterdir():
            file.unlink()  # wangcoin-status --release, while the pause goes on
        m.tick()
        assert m.status(0)["why"] == "a job holds its lock"
        assert m.status()["used"][CARD_0] is None
        m.gpus[CARD_0] = gpu(71)
        m.jump(30)
        m.tick(3)
        assert m.status()["used"][CARD_0] == "process 71 uses it"


def test_after_one_failed_sample_nobody_can_tell_who_uses_a_card(m):
    """The miners go on until the second."""
    m.until_mining()
    m.refuses = "nvml: x"
    m.tick(2)
    status = m.status()
    assert status["cards"]["0"]["doing"] == "mining" and m.controller.bad_samples == 1
    assert status["used"][CARD_0] == "no GPU sample: nvml: x"
    m.refuses = None
    m.tick(2)
    assert m.status()["used"][CARD_0] is None


# Controller: hours.jsonl


def pressure(m, value):
    (m.p.cgroup / "wangcoin.slice").mkdir(exist_ok=True)
    (m.p.cgroup / "wangcoin.slice/cpu.pressure").write_text(
        f"some avg10=1.00 avg60=2.00 avg300={value} total=5\nfull avg300=99.00\n"
    )


def test_mining_for_a_test_is_no_mining_time(m, monkeypatch):
    """The market job would expect the pool to have paid for it."""
    monkeypatch.setattr(controller, "TEST_PROFILE", "fake")
    m.until_mining()
    m.tick(10, seconds=30)
    line = m.status()["hour"]["cards"]["0"]
    assert m.status(0)["doing"] == "mining"
    assert line["mining_s"] == 0 and line["idle_s"] >= 300


def test_an_hour(m):
    """Card 0: 15 min used at 50%, 15 min reserved at 0%, 10 idle, 20 min mining."""
    file = m.host.hold(0, "sticky", "somebody")
    m.gpus[CARD_0] = gpu(util=50, temp=50)
    m.time = HOUR_START - 600
    m.begin()
    for second in range(-570, 3600, 30):
        if second == 900:  # the sampler that runs already
            m.gpus[CARD_0] = gpu(util=0, temp=45)
            m.samplers[-1].output = json.dumps({"ok": True, "gpus": m.gpus})
        if second == 1800:
            file.unlink()
        if second == 2700:
            m.gpus[CARD_0] = gpu(util=99, temp=71, throttle=0x20)
        if second == 2760:
            m.gpus[CARD_0] = gpu(util=99, temp=66)
        m.tick(seconds=30)
    assert {line["hour"] for line in m.hours()} == {HOUR_START - 3600}
    before = len(m.hours())
    m.tick(seconds=30)
    lines = m.hours()[before:]
    assert [line["minor"] for line in lines] == [0, 1, 2, 3]
    assert lines[0] == {
        "hour": HOUR_START,
        "minor": 0,
        "mining_s": 1200,
        "used_s": 900,
        "held_idle_s": 900,
        "idle_s": 600,
        "temp_max": 71,
        "throttle_s": 60,
        "starved": False,
    }


@pytest.mark.parametrize("high,starved", [(29, False), (30, True)])
def test_a_starved_hour(m, high, starved):
    m.time = HOUR_START
    m.begin()
    for minute in range(60):
        pressure(m, 20.1 if minute < high else 20.0)
        m.tick(seconds=60)
    assert [line["starved"] for line in m.hours()] == [starved] * 4


def test_a_reserved_card_that_cannot_be_sampled(m):
    m.time = HOUR_START
    m.host.hold(0, "sticky", "somebody")
    m.begin()
    m.tick(20, seconds=30)
    m.refuses = "nvml: x"
    m.tick(100, seconds=30)
    line = m.hours()[0]
    assert 570 <= line["held_idle_s"] <= 660 and line["used_s"] >= 2900


def test_a_restart_within_the_hour(m):
    m.time = HOUR_START
    m.begin()
    m.tick(40, seconds=30)
    m.restart()  # 60 s
    m.tick(78, seconds=30)
    line = m.hours()[0]
    parts = [line[key] for key in ("mining_s", "used_s", "held_idle_s", "idle_s")]
    assert line["hour"] == HOUR_START and sum(parts) == 3540
    assert len(m.hours()) == 4


@pytest.mark.parametrize("fails", ["dpkg_busy", "_write"])
def test_an_hour_is_written_once(m, monkeypatch, fails):
    """A tick that fails before or after the hour is written does not repeat it."""
    m.time = HOUR_START
    m.begin()
    m.tick(119, seconds=30)
    m.jump(30)  # the next tick is the first of the next hour
    with monkeypatch.context() as patch, pytest.raises(ZeroDivisionError):
        patch.setattr(controller, fails, lambda *_: 1 / 0)
        m.controller.tick()
    assert len(m.hours()) == (4 if fails == "_write" else 0)
    m.begin()
    m.tick(2)
    assert [line["minor"] for line in m.hours()] == [0, 1, 2, 3]


def test_an_hour_that_does_not_fit_on_the_disk(m):
    file = m.state / "hours.jsonl"
    before = '{"hour": 1}\n' * 100_000  # larger than anything else written here
    file.write_text(before)
    m.time = HOUR_START
    m.begin()
    m.tick(119, seconds=30)
    m.jump(30)
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(before) + 250, limits[1]))
    try:
        with pytest.raises(OSError, match=r"hours\.jsonl"):
            m.controller.tick()
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert file.read_text() == before
    m.begin()
    m.tick()
    assert [line["minor"] for line in m.hours()[100_000:]] == [0, 1, 2, 3]


def test_a_restart_after_the_hour(m):
    m.time = HOUR_START
    m.begin()
    m.tick(100)
    m.jump(3600)
    m.begin()
    m.tick()
    assert len(m.hours()) == 4
    assert sum(m.hours()[0][key] for key in ("used_s", "idle_s")) == 300
    assert m.hours()[0]["hour"] == HOUR_START


# Controller: the live tests


def live(m, monkeypatch, idle="20"):
    (m.p.state / "live-test").touch()
    if idle is not None:
        monkeypatch.setenv("WANGCOIN_TEST_IDLE_S", idle)


def test_live_a_short_idle_time(m, monkeypatch):
    live(m, monkeypatch)
    m.begin()
    m.tick(7)
    assert m.calls == []  # the first sample came in after 3 s
    m.tick()
    assert len(m.calls) == 4


@pytest.mark.parametrize("idle", ["19", "0", "-5", "x", "", "nan"])
def test_live_no_shorter_than_twenty(m, monkeypatch, capsys, idle):
    live(m, monkeypatch, idle)
    m.begin()
    m.tick(10, seconds=30)
    assert m.calls == []
    assert "WANGCOIN_TEST_IDLE_S" in capsys.readouterr().err


def test_live_mode_only_with_its_file(m, monkeypatch, capsys):
    monkeypatch.setenv("WANGCOIN_TEST_IDLE_S", "20")
    m.decide(tests={"0": {"id": 1, "args": "cat /home"}, "1": "damaged"})
    m.begin()
    m.tick(10, seconds=30)
    assert "unused" in m.status(0)["why"]
    assert m.calls == [] and "test" not in m.status(0)
    assert capsys.readouterr().err.count("WANGCOIN_TEST_IDLE_S") == 1


def test_live_a_test_runs_once(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    test = {"id": 7, "args": "cat  /home"}
    m.decide(None, tests={"0": test})
    m.begin()
    m.tick()
    assert m.calls == ["start 0: test cat /home"]  # without the ten minutes
    assert "test" not in m.status(0)
    m.ends(0, 1)
    m.tick()
    assert m.status(0)["test"] == {"id": 7, "exit": 1}
    m.tick(5)
    m.restart()
    m.tick(5)
    assert len(m.calls) == 1 and m.status(0)["test"] == {"id": 7, "exit": 1}
    m.decide(None, tests={"0": test | {"id": 8}})
    m.tick()
    assert len(m.calls) == 2


def test_live_tests_that_fail_do_not_block(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    m.begin()
    m.tick()
    for number in range(6):
        m.decide(None, tests={"0": {"id": number, "args": "net 1.1.1.1 443"}})
        m.tick()
        assert len(m.calls) == number + 1
        m.ends(0, 1)
        m.tick()
        assert m.status(0)["test"] == {"id": number, "exit": 1}


def test_live_a_test_waits_until_the_card_is_unused(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    file = m.host.hold(0, "sticky", "somebody")
    m.decide(tests={"0": {"id": 1, "args": "hostile 0"}})
    m.begin()
    m.tick(5)
    assert m.calls == []
    file.unlink()
    m.tick()
    assert m.calls == ["start 0: test hostile 0"]


def test_live_a_test_takes_the_place_of_the_miner(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    m.until_mining()
    m.decide(tests={"0": {"id": 1, "args": "tamper"}})
    m.tick(2)
    assert m.calls == ["stop 0: no permit", "start 0: test tamper"]
    m.ends(0, 0)
    m.tick(2)
    assert m.calls[2:] == ["start 0: mine fake"]


def test_live_a_test_that_is_evicted_has_ended(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    m.decide(None, tests={"0": {"id": 1, "args": "mine"}})
    m.begin()
    m.tick()
    m.host.hold(0, "sticky", "somebody")
    m.tick(3)
    assert m.status(0)["test"] == {"id": 1, "exit": -9}
    assert m.calls == ["start 0: test mine", "stop 0: no permit"]


def test_live_results_go_with_the_live_mode(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    m.decide(None, tests={"0": {"id": 1, "args": "tamper"}})
    m.begin()
    m.tick()
    m.ends(0, 1)
    m.tick()
    assert "test" in m.status(0)
    (m.p.state / "live-test").unlink()
    m.tick()
    assert "test" not in m.status(0)
    live(m, monkeypatch, idle=None)  # another run of live.py
    m.tick()
    assert len(m.calls) == 2


def test_live_a_memory_test_of_the_script_writes_no_record(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    before = m.residue(0)
    m.decide(None, tests={"0": {"id": 1, "args": "residue"}})
    m.begin()
    m.tick()
    m.ends(0, 10)
    m.tick()
    assert m.residue(0) == before and m.status(0)["test"]["exit"] == 10


# Controller: its own starts


def crash(m, times=1):
    for _ in range(times):
        m.restart()
        m.tick(2)


def test_the_third_unplanned_start_in_a_day_alerts(m):
    m.begin()
    crash(m, 2)
    assert m.sent == []
    crash(m)
    assert len(m.sent) == 1
    crash(m)
    assert len(m.sent) == 1


def test_starts_that_do_not_count(m):
    m.begin()
    for n in range(4):
        file = m.p.state / "enabled"
        os.utime(file, ns=(n, n))  # wangcoin-start touches it
        crash(m)
    m.p = dataclasses.replace(m.p, boot_id=EARLIER_BOOT)  # another boot
    crash(m)
    crash(m, 2)
    assert m.sent == []


def test_starts_of_the_day_before_do_not_count(m):
    m.begin()
    crash(m, 2)
    m.jump(86400)
    crash(m)
    assert m.sent == []


@pytest.mark.parametrize("name", ["starts.json", "alerts.json", "status.json"])
def test_a_damaged_file_of_its_own(m, name):
    m.begin()
    (m.state / name).write_text('{"')
    m.restart()
    m.tick(2)
    assert m.status(0)["doing"] == "waiting"


# The program itself


def test_notify(monkeypatch):
    name = f"wangcoin-test-{os.getpid()}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as service:
        service.bind("\0" + name)
        monkeypatch.setattr(controller, "NOTIFY_SOCKET", "@" + name)
        controller.notify("WATCHDOG=1")
        assert service.recv(100) == b"WATCHDOG=1"
    monkeypatch.setattr(controller, "NOTIFY_SOCKET", None)
    controller.notify("WATCHDOG=1")  # by hand, without systemd


def test_its_children_do_not_notify():
    """systemctl would, and systemd logs each message that is not from the service."""
    code = "import os; from wangcoin.controller import NOTIFY_SOCKET as n; print(n, "
    out = subprocess.run(
        [sys.executable, "-B", "-c", code + "'NOTIFY_SOCKET' in os.environ)"],
        env={"NOTIFY_SOCKET": "/run/x", "PYTHONPATH": str(SOURCE)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout == "/run/x False\n"


def test_run():
    done = controller.run(["sh", "-c", "echo out; echo err >&2; exit 5"], 5, **PIPES)
    assert (done.returncode, done.stdout, done.stderr) == (5, "out\n", "err\n")


def test_run_does_not_wait_for_a_command_that_cannot_be_killed(monkeypatch):
    killed = []
    monkeypatch.setattr(subprocess.Popen, "kill", lambda child: killed.append(child))
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        controller.run(["sleep", "2"], 0.05, **PIPES)
    assert time.monotonic() - began < 1 and len(killed) == 1


def test_a_full_socket_does_not_block():
    """systemd does not read: a message is lost, and the next tick sends another."""
    name = f"wangcoin-test-{os.getpid()}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as service:
        service.bind("\0" + name)
        code = f"import sys; sys.path[:0] = [{str(SOURCE)!r}]\n"
        code += "from wangcoin.controller import notify\n"
        code += "for _ in range(5000): notify('WATCHDOG=1')"
        environ = {"NOTIFY_SOCKET": "@" + name}
        argv = [sys.executable, "-B", "-c", code]
        subprocess.run(argv, env=environ, timeout=5, check=True)


def test_lives_elsewhere():
    own = Path("/proc/self/cgroup").read_text().strip().removeprefix("0::")
    assert controller.lives_elsewhere(os.getpid(), f"/wangcoin.slice/{miner_unit(0)}")
    assert not controller.lives_elsewhere(os.getpid(), own)
    with subprocess.Popen(["true"]) as child:
        while "Z" not in Path(f"/proc/{child.pid}/stat").read_text():
            time.sleep(0.001)
        assert not controller.lives_elsewhere(child.pid, own)  # a zombie
        assert controller.lives_elsewhere(child.pid, "/")
        child.wait()
    assert not controller.lives_elsewhere(child.pid, "/")  # gone


def test_it_is_a_program():
    file = Path(controller.__file__)
    assert os.access(file, os.X_OK)
    assert file.read_text().startswith("#!/usr/bin/python3 -I\n")


def test_the_loop_keeps_its_pace_and_a_raising_tick_ends_it():
    times = iter([0.0, 0.5, 3.0, 9.0, 9.0])
    ticks, slept = [], []

    def tick():
        ticks.append(1)
        if len(ticks) == 3:
            raise RuntimeError

    with pytest.raises(RuntimeError):
        controller.loop(SimpleNamespace(tick=tick), lambda: next(times), slept.append)
    assert slept == [2.5, 0]
