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
from wangcoin.controller import (
    CALM_S,
    READINGS,
    Card,
    Controller,
    Facts,
    Seen,
    Supply,
    step,
    used_reason,
)

LETTERS = {minor: letter for letter, minor in sorted(GPUS.values(), key=lambda g: g[1])}
SLOTS = {minor: slot for slot, (_, minor) in GPUS.items()}
SOURCE = Path(controller.__file__).parents[1]
CARD_0, CARD_1 = uuid(LETTERS[0]), uuid(LETTERS[1])
HOUR_START = 1_800_000_000 // 3600 * 3600  # a full hour of the wall clock
DAY = 86400
IDLE = Seen(None, False, False, None)
PIPES = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}


# step()


def seen(used=None, populated=False, net_active=False, exit_code=None) -> Seen:
    return Seen(used, populated, net_active, exit_code)


def mining_card(since: float = 1000.0) -> Card:
    card = Card(0, "u", idle_since=since - 600)
    assert step(card, IDLE, since, True) == "start"
    return card


def test_two_minutes():
    c = Card(0, "u")
    assert [step(c, IDLE, t, True) for t in (100, 160, 219)] == [None] * 3
    assert step(c, IDLE, 220, True) == "start"
    assert c.running and c.started_at == 220


def test_use_resets():
    c = Card(0, "u")
    step(c, IDLE, 100, True)
    assert step(c, seen(used="a job"), 210, True) is None and c.idle_since is None
    assert [step(c, IDLE, t, True) for t in (220, 300, 339)] == [None] * 3
    assert step(c, IDLE, 340, True) == "start"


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


def test_unrequested_exit_waits_two_minutes_again():
    c = mining_card()
    step(c, seen(populated=True, net_active=True), 5000, True)
    assert step(c, seen(exit_code=1), 5003, True) is None
    assert step(c, IDLE, 5122, True) is None
    assert step(c, IDLE, 5123, True) == "start"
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
    assert waits == [120, 120, 1800, 3600, 7200, 14400, 14400, 14400]


def test_a_miner_that_runs_ends_the_row_of_kept_out_starts():
    c = mining_card()
    c.kept_out = 2
    step(c, seen(net_active=True), c.started_at + 1, True)
    assert c.kept_out == 2
    step(c, seen(populated=True, net_active=True), c.started_at + 4, True)
    assert c.kept_out == 0


def test_an_hour_of_waiting_for_a_start_does_not_reset_the_failures():
    c = mining_card()
    c.fails = 2
    step(c, seen(net_active=True), c.started_at + 3600, True)
    assert c.fails == 2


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
        assert step(c, IDLE, now + 119, True) is None
        assert step(c, IDLE, now + 120, True) == "start"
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


def test_a_start_that_the_host_kept_out_says_nothing_about_the_miner():
    """However often: two unused minutes, and none of the longer waits. What fails after
    it is a first failure."""
    c = mining_card()
    for n in range(1, 8):
        now = fail(c, controller.KEPT_OUT, after=300 if n % 2 else 3)
        assert (c.fails, c.kept_out) == (0, n)
        assert step(c, IDLE, now + 119, True) is None
        assert step(c, IDLE, now + 120, True) == "start"
    fail(c, 1)
    assert (c.fails, c.kept_out) == (1, 0)


def test_a_kept_out_start_leaves_the_failures_before_it_as_they_are():
    c = mining_card()
    c.fails = 2
    now = fail(c, controller.KEPT_OUT)
    step(c, IDLE, now + 600, True)
    assert c.fails == 2
    now = fail(c, 1)
    assert c.fails == 3 and step(c, IDLE, now + 1799, True) is None


@pytest.mark.parametrize("used", [True, False])
def test_a_kept_out_start_that_is_over_anyway_is_not_counted(used):
    """Somebody uses the card, or the controller has taken the start back."""
    c = mining_card()
    c.kept_out = 1
    c.asked_stop = not used
    now = c.started_at + 3
    step(c, seen("a job" if used else None, exit_code=controller.KEPT_OUT), now, True)
    assert (c.fails, c.kept_out) == (0, 1)


def test_a_shorter_idle_time_for_the_live_tests():
    c = Card(0, "u")
    assert step(c, IDLE, 100, True, 20) is None
    assert step(c, IDLE, 119, True, 20) is None
    assert step(c, IDLE, 120, True, 20) == "start"
    assert step(Card(1, "u"), IDLE, 100, True, 0) == "start"


# used_reason()


def gpu(*pids, util=0, temp=40, throttle=0) -> dict:
    fields = {"util": util, "temp": temp, "power": 21.0, "throttle": throttle}
    return {"pids": list(pids), "limit": 350.0, **fields}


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
        self.unmet = set()  # cards whose miner does not start: "Dependency failed"
        self.bound = {}  # card -> the host's service that a drop-in binds its miner to
        self.unshown = set()  # units of which `systemctl show` prints nothing
        self.lingering = set()  # cards whose network outlives its miner and every stop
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
            "supplies": [],
        }
        self.base = {}  # supply -> its load in W without the cards
        self.sensor = {}  # supply -> arguments for its next readers' Child
        self.readers = []
        self.draws = dict.fromkeys(LETTERS, 300.0)  # W, of a card with a miner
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

    # power supplies

    def supply(self, name, watts, *minors, base=100.0):
        """One more supply in host.json, with its sensor as the kernel shows it."""
        folder = self.host.root / f"usb/{name}/{name}:1.0/dev/hwmon/hwmon4"
        folder.mkdir(parents=True)
        (folder / "power1_input").touch()
        entry = {"name": name, "watts": watts}
        entry["sensor"] = str(folder.parents[3] / "*/*/hwmon/hwmon*/power1_input")
        entry["cards"] = [uuid(LETTERS[minor]) for minor in minors]
        self.settings["supplies"].append(entry)
        self.base[name] = base

    def power(self, minor):
        """What a card draws now."""
        return self.draws[minor] if self.pids.get(minor) else 20.0

    def load(self, name):
        """What the sensor of a supply shows now."""
        [entry] = [s for s in self.settings["supplies"] if s["name"] == name]
        on = [n for n, letter in LETTERS.items() if uuid(letter) in entry["cards"]]
        return self.base[name] + sum(map(self.power, on))

    def mined(self):
        return [minor for minor in LETTERS if self.pids.get(minor)]

    # systemd

    def unit(self, name):
        blank = {"Id": name, "ActiveState": "inactive", "Job": "", "InvocationID": ""}
        blank |= {"ExecMainCode": "0", "ExecMainStatus": "0", "Result": "success"}
        return self.units.setdefault(name, blank)

    def miner(self, minor):
        return self.unit(miner_unit(minor))

    def network(self, minor):
        return self.unit(f"wangcoin-net@{minor}.service")

    def shown(self, name):
        """What `systemctl show` prints of a unit: of a miner's, also what it is bound
        to by its file and by a drop-in of the host."""
        unit = self.unit(name)
        if miner := re.fullmatch(r"wangcoin-miner@(\d+)\.service", name):
            n = int(miner[1])
            bound = f"wangcoin.service wangcoin-net@{n}.service {self.bound.get(n, '')}"
            unit = unit | {"BindsTo": bound.strip()}
        return "\n".join(map("=".join, unit.items()))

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
        if minor in self.unmet:  # the unit stays as it was, and the network up
            self.network(minor)["ActiveState"] = "active"
            return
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
        if self.pids.get(minor):
            if minor not in self.stuck:
                self.ends(minor, "KILL")
        elif minor not in self.lingering:  # PartOf= in the network's unit
            self.network(minor)["ActiveState"] = "inactive"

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
            blocks = (self.shown(u) for u in units if u not in self.unshown)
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
            seen = dict(self.gpus)
            for minor, letter in LETTERS.items():
                if card := seen.get(uuid(letter)):
                    card["power"] = self.power(minor)
                    pids = [*card["pids"], *sorted(self.pids.get(minor, ()))]
                    seen[uuid(letter)] = card | {"pids": pids}
            out = {"ok": True, "gpus": seen}
            if self.refuses:
                out = {"ok": False, "why": self.refuses}
            given = {"status": 3 if self.refuses else 0, "output": json.dumps(out)}
            child = Child(**{**given, **self.sampler})
            self.samplers.append(child)
            self.sampled_at.append(self.now)
        elif argv[0] == "/usr/bin/cat":
            [file] = argv[1:]
            name = Path(file).parents[4].name
            assert Path(file).is_file() and Path(file).name == "power1_input"
            given = {"output": f"{self.load(name) * 1e6:.0f}\n"}
            child = Child(**{**given, **self.sensor.get(name, {})})
            self.readers.append(child)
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
        """Starts the controller and lets two idle minutes pass."""
        self.begin()
        self.tick()  # the first sample is in: from here on the cards are unused
        self.jump(117)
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


def test_starts_every_free_card_after_two_minutes(m):
    m.begin()
    m.tick()
    m.jump(114)
    m.tick()
    assert m.calls == []
    assert m.status(0)["doing"] == "waiting" and m.status(0)["idle_s"] == 117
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


def test_a_job_takes_the_card_two_more_minutes(m):
    m.until_mining()
    m.host.cgroup("/user.slice/job.scope", True)
    file = m.host.hold(1, target="/user.slice/job.scope")
    m.tick(2)
    m.host.cgroup("/user.slice/job.scope", False)
    m.calls.clear()
    m.tick()
    assert not file.exists()  # the registration of an ended job is removed
    m.tick(39)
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
    m.jump(117)
    m.tick()  # starts all of them
    looked.clear()
    m.ends(3, 1)
    m.tick()
    assert looked == ["3"]


def test_a_lock_taken_while_the_start_is_queued(m):
    m.begin()
    m.tick()
    m.jump(117)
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
    m.jump(117)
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
    m.tick(5)  # not yet the 15 s after which the end of that network is asked for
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


# Controller: a network that stays up without a miner


def left_up(m):
    """The start of card 0 ends with a failed dependency: no miner runs, and the network
    that systemd started for it stays up. The last tick here is the first to see it."""
    m.decide(cards=[0])
    m.unmet = {0}
    m.begin()
    m.tick()
    m.jump(117)
    m.tick()
    assert m.calls == ["start 0: mine fake"] and m.network(0)["ActiveState"] == "active"
    m.calls.clear()
    m.tick()
    assert not m.controller.cards[0].running


def test_a_network_without_a_miner_is_ended_after_15_seconds(m):
    left_up(m)
    m.tick(4)
    assert m.calls == [] and m.network(0)["ActiveState"] == "active"
    m.tick()
    assert m.calls == ["stop 0: no permit"]  # the miner's unit: PartOf= does the rest
    assert m.network(0)["ActiveState"] == "inactive"


def test_the_card_is_tried_again_once_that_network_has_ended(m):
    left_up(m)
    m.tick(5)
    m.unmet = set()
    m.jump(99)
    m.tick()
    assert m.calls == ["stop 0: no permit"]  # two unused minutes, as after any failure
    m.tick()
    assert m.calls[1:] == ["start 0: mine fake"] and m.pids[0]


def test_a_network_that_ends_within_15_seconds_is_not_asked_for(m):
    m.until_mining()
    m.lingering = {0}
    m.ends(0, 1)
    m.tick(5)  # seen without its miner for 12 s
    m.network(0)["ActiveState"] = "inactive"
    m.tick(10)
    assert m.calls == []


def test_the_ask_is_repeated_every_15_seconds_while_the_network_stays(m):
    m.lingering = {0}
    left_up(m)
    asked = []
    for seconds in range(3, 63, 3):
        m.tick()
        if m.calls:
            assert m.calls == ["stop 0: no permit"]
            asked.append(seconds)
            m.calls.clear()
    assert asked == [15, 30, 45, 60]


def test_a_network_that_does_not_end_is_told_after_five_minutes(m):
    m.lingering = {0}
    left_up(m)
    m.tick(99)  # 297 s
    assert m.sent == [] and m.controller.queue == []
    m.tick()
    assert [entry["key"] for entry in m.controller.queue] == [f"net-{CARD_0}"]
    m.tick()
    ((_, text),) = m.sent
    assert "card 0 is not mined on" in text
    assert f"`systemctl stop {m.controller._net_unit(0)}`" in text
    m.tick(200)
    assert len(m.sent) == 1


def test_each_network_that_does_not_end_is_told_at_its_own_time(m):
    """And asked to end at its own times, not when the ask for another one is due."""
    m.lingering = {0, 1}
    m.until_mining()
    m.ends(0, 1)
    m.tick(2)
    m.ends(1, 1)  # six seconds after the other
    # In seconds since the first of them was seen without its miner.
    asked, raised = {}, {}  # stop -> when it was sent; key -> when it was raised
    for seconds in range(6, 312, 3):
        m.calls.clear()
        m.tick()
        for call in m.calls:
            asked.setdefault(call, []).append(seconds)
        for entry in m.controller.queue:
            raised.setdefault(entry["key"], seconds)
    assert asked == {
        "stop 0: no permit": [*range(15, 312, 15)],
        "stop 1: no permit": [*range(21, 312, 15)],  # 15 s after its own beginning
    }
    assert raised == {f"net-{CARD_0}": 300, f"net-{CARD_1}": 306}
    assert [text[:6] for _, text in m.sent] == ["card 0", "card 1"]


def test_networks_that_are_due_in_the_same_tick_are_all_asked_to_end(m):
    m.lingering = {0, 1}
    m.until_mining()
    m.ends(0, 1)
    m.ends(1, 1)
    asked = {}  # stop -> the seconds, since both were seen without a miner, of each ask
    for seconds in range(0, 48, 3):
        m.calls.clear()
        m.tick()
        for call in m.calls:
            asked.setdefault(call, []).append(seconds)
    assert asked == {
        "stop 0: no permit": [15, 30, 45],
        "stop 1: no permit": [15, 30, 45],
    }


def test_the_five_minutes_begin_anew_when_a_network_is_left_up_again(m):
    m.lingering = {0}
    left_up(m)
    m.tick(80)  # 240 s
    m.network(0)["ActiveState"] = "inactive"
    m.tick()
    m.network(0)["ActiveState"] = "active"
    m.tick(100)  # 297 s since it was seen again
    assert m.sent == [] and m.controller.queue == []
    m.tick()
    assert [entry["key"] for entry in m.controller.queue] == [f"net-{CARD_0}"]


def test_a_network_that_stays_for_more_than_a_day_is_told_once(m):
    """And once more when it is left up another time."""
    m.lingering = {0}
    left_up(m)
    for _ in range(30):  # hours
        m.jump(3600)
        m.tick(2)
    assert sum("does not end" in text for _, text in m.sent) == 1
    m.network(0)["ActiveState"] = "inactive"
    m.tick()
    m.network(0)["ActiveState"] = "active"
    m.tick(102)  # 300 s, and one tick more for the alert command
    assert sum("does not end" in text for _, text in m.sent) == 2


def test_a_second_time_within_a_day_is_told_when_the_day_is_over(m):
    """The same key is sent once a day; what is held back then is not lost."""
    told = lambda: sum("does not end" in text for _, text in m.sent)  # noqa: E731
    m.lingering = {0}
    left_up(m)
    m.tick(102)
    assert told() == 1
    m.network(0)["ActiveState"] = "inactive"
    m.tick()
    m.network(0)["ActiveState"] = "active"
    m.tick(102)
    assert told() == 1
    for _ in range(25):  # hours
        m.jump(3600)
        m.tick(2)
    assert told() == 2
    for _ in range(30):
        m.jump(3600)
        m.tick(2)
    assert told() == 2


def test_an_alert_that_still_waits_does_not_count_for_a_second_time(m, utc):
    """It is that of the first time, held back by the quiet hours. The second time gets
    its own when the key may be sent again, once."""
    told = lambda: sum("does not end" in text for _, text in m.sent)  # noqa: E731
    m.settings["quiet"] = ["21:00", "07:00"]
    at(m, "22:00")
    m.lingering = {0}
    left_up(m)
    m.tick(100)
    m.network(0)["ActiveState"] = "inactive"
    m.tick()
    m.network(0)["ActiveState"] = "active"
    m.tick(101)  # 300 s since it was seen again
    assert m.sent == []
    assert [entry["key"] for entry in m.controller.queue] == [f"net-{CARD_0}"]
    at(m, "07:00")
    m.tick(2)
    assert told() == 1  # that of the first time
    for _ in range(25):  # hours
        m.jump(3600)
        m.tick(2)
    assert told() == 2
    for _ in range(30):
        m.jump(3600)
        m.tick(2)
    assert told() == 2


def test_the_status_says_that_a_network_that_stays_up_is_ending(m):
    m.lingering = {0}
    left_up(m)
    m.jump(117)
    m.tick()  # its two unused minutes are over: only that network keeps its miner out
    assert m.calls == ["stop 0: no permit"] and m.status(0)["doing"] == "waiting"
    assert m.status(0)["why"] == "the network of its last run is ending"


def test_no_ask_while_the_miner_runs(m):
    m.until_mining()
    m.tick(10)
    assert m.calls == []


def test_no_ask_while_processes_are_in_the_miners_cgroup(m):
    """They are stopped in every tick, as a miner that nobody started."""
    left_up(m)
    m.stuck = {0}
    m.populate(0, 4711)
    m.commands.clear()
    m.tick(10)
    verbs = [argv[1] for argv in m.commands if argv[0] == "systemctl"]
    assert verbs == ["show", "stop"] * 10


@pytest.mark.parametrize("busy", ["miner", "network", "cgroup", "state"])
def test_no_ask_while_a_job_is_queued_or_the_cgroup_cannot_be_read(m, busy):
    """Nor while the miner unit is not at rest, whatever its cgroup shows."""
    left_up(m)
    events = m.host.cgroup(f"/wangcoin.slice/{miner_unit(0)}", False) / "cgroup.events"
    if busy == "cgroup":
        events.chmod(0)
    elif busy == "state":
        m.miner(0)["ActiveState"] = "deactivating"
    else:
        {"miner": m.miner, "network": m.network}[busy](0)["Job"] = "4711"
    m.tick(10)
    assert m.calls == []
    events.chmod(0o600)
    m.miner(0)["Job"] = m.network(0)["Job"] = ""
    m.miner(0)["ActiveState"] = "inactive"
    m.tick(5)
    assert m.calls == []  # the 15 s begin anew
    m.tick()
    assert m.calls == ["stop 0: no permit"]


def test_no_ask_while_systemd_does_not_show_the_miner_unit(m):
    left_up(m)
    real = m.run

    def unshown(argv, **more):  # what `show` prints, without the block of that unit
        done = real(argv, **more)
        if argv[1] == "show":
            blocks = done.stdout.strip().split("\n\n")
            rest = [b for b in blocks if not b.startswith(f"Id={miner_unit(0)}\n")]
            done.stdout = "\n\n".join(rest) + "\n"
        return done

    m.run = unshown
    m.tick(10)
    assert m.calls == [] and m.network(0)["ActiveState"] == "active"
    m.run = real
    m.tick(5)
    assert m.calls == []  # the 15 s begin anew
    m.tick()
    assert m.calls == ["stop 0: no permit"]


def test_no_ask_in_a_tick_that_orders_a_start(m, monkeypatch):
    """step() orders none while the network is up. If it did, the ask would stop the
    miner that has just been started."""
    real = controller.step

    def blind(card, seen, *more):  # does not look at the network
        return real(card, dataclasses.replace(seen, net_active=False), *more)

    monkeypatch.setattr(controller, "step", blind)
    m.lingering = {0}
    m.until_mining()
    m.ends(0, 1)
    m.tick(40)  # the two unused minutes after it are over in the next tick
    assert m.calls == ["stop 0: no permit"] * 7  # the last one 15 s before that
    m.calls.clear()
    m.tick()
    assert m.calls == ["start 0: mine fake"]


def test_the_ask_is_the_last_command_of_a_tick(m):
    """After the stops, the starts and the kernel log: a slow ask holds none of them up."""
    m.lingering = {0}
    m.until_mining()
    m.tick(14)  # in 18 s the kernel log is read again
    m.ends(0, 1)
    m.tick(4)  # its network was seen without it for 9 s
    (m.p.run / "permit/2").write_text("mine other\n")  # its miner is started anew
    m.tick()
    assert m.calls == ["stop 2: no permit"]
    m.host.hold(1, "sticky", "wolf")
    m.commands.clear()
    m.tick()  # the ask is due, and so are a stop, that start and the kernel log
    assert m.calls[1:] == [
        "stop 1: no permit",
        "start 2: mine fake",
        "stop 0: no permit",
    ]
    assert [" ".join(argv[:2]) for argv in m.commands] == [
        "systemctl show",
        "systemctl stop",
        "systemctl start",
        "journalctl -k",
        "systemctl stop",
    ]


def test_no_ask_late_in_a_tick(m, monkeypatch):
    left_up(m)
    m.tick(4)
    real = controller.live_claims
    monkeypatch.setattr(controller, "live_claims", lambda *a: m.jump(10) or real(*a))
    m.tick()
    assert m.calls == []
    monkeypatch.setattr(controller, "live_claims", real)
    m.tick()
    assert m.calls == ["stop 0: no permit"]


def test_the_next_ask_comes_15_seconds_after_the_last_one_went_out(m, monkeypatch):
    """Not after the beginning of its tick, which can be slow before the ask."""
    m.lingering = {0}
    left_up(m)
    m.tick(4)
    real = controller.live_claims
    monkeypatch.setattr(controller, "live_claims", lambda *a: m.jump(5) or real(*a))
    m.tick()  # the ask goes out 5 s after this tick began
    monkeypatch.setattr(controller, "live_claims", real)
    assert len(m.calls) == 1
    m.tick(4)  # 12 s after the ask, 17 s after the beginning of its tick
    assert len(m.calls) == 1
    m.tick()
    assert len(m.calls) == 2


def test_an_ask_that_fails_does_not_end_the_controller(m, capsys):
    """As a miner that cannot be stopped does after a minute."""
    left_up(m)
    m.failing = {"stop"}
    tried = []
    for seconds in range(3, 123, 3):
        m.commands.clear()
        m.tick()
        tried += [seconds for argv in m.commands if argv[1] == "stop"]
    assert tried == [15, 30, 45, 60, 75, 90, 105, 120]  # not in every tick
    assert m.calls == [] and m.controller.stops_fail_since is None
    line = "card 0: stop: the network of its last run has not ended"
    assert capsys.readouterr().err.splitlines().count(line) == 1  # none was taken
    m.failing = set()
    m.tick(4)
    assert m.calls == []  # a refused ask is one too: the next comes 15 s after it
    m.tick()
    assert m.calls == ["stop 0: no permit"]


def test_an_ask_that_hangs_holds_nothing_up(m):
    m.lingering = {0}
    m.until_mining()
    m.ends(0, 1)
    m.tick(5)  # its network was seen without it for 12 s
    real, hung = m.run, []

    def hangs(argv, **more):  # only the ask: card 0 has no miner that could be stopped
        if argv[1] == "stop" and miner_unit(0) in argv:
            hung.append(m.now)
            m.jump(more["timeout"])
            raise subprocess.TimeoutExpired(argv, more["timeout"])
        return real(argv, **more)

    m.run = hangs
    m.jump(3)
    before = m.now
    m.watchdog.clear()
    m.controller.tick()
    assert hung == [before] and m.now == before + 3  # its time limit, and no more
    assert m.watchdog == [("WATCHDOG=1", before + 3)]
    m.host.hold(1, "sticky", "wolf")
    m.tick()
    assert m.calls == ["stop 1: no permit"] and not m.pids[1]
    m.tick(2)
    m.host.hold(2, "sticky", "wolf")
    m.tick()  # the ask is due again, and hangs again
    assert m.calls[1:] == ["stop 2: no permit"] and not m.pids[2]
    assert hung == [before, before + 15]


def test_the_ask_is_not_the_stop_that_a_foreign_miner_waits_for(m):
    """Whether systemd refuses the ask or takes it."""
    left_up(m)
    (m.p.run / "permit/7").write_text("mine other\n")  # a card nobody knows
    m.failing = {"stop"}
    m.tick(5)
    assert m.calls == [] and m.controller.foreign == {7}
    since = m.controller.stops_fail_since
    assert since == m.now - 12  # when the first stop of that miner failed
    m.failing = set()
    real = m.run

    def refused(argv, **more):  # only the stop of that miner
        if argv[1] == "stop" and miner_unit(7) in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="refused")
        return real(argv, **more)

    m.run = refused
    m.tick(5)
    assert m.calls == ["stop 0: no permit"] and m.controller.foreign == {7}
    assert m.controller.stops_fail_since == since  # the ask that worked left it alone
    m.run = real
    m.tick()
    assert m.calls[1:] == ["stop 7: no permit"]


def test_one_log_line_for_each_time_a_network_is_left_up(m, capsys):
    m.lingering = {0}
    left_up(m)
    capsys.readouterr()
    m.tick(20)
    assert len(m.calls) == 4 and capsys.readouterr().err.count("has not ended") == 1
    m.network(0)["ActiveState"] = "inactive"
    m.tick()
    m.network(0)["ActiveState"] = "active"
    m.tick(6)
    assert len(m.calls) == 5 and capsys.readouterr().err.count("has not ended") == 1


# Controller: Wolf writes its claim some seconds before it registers its cards


def claim(m, name="wolf"):
    folder = m.host.root / "claims"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"{BOOT}\nhow to release it\n")
    return folder / name


def test_no_miner_starts_before_wolf_has_registered(m):
    m.begin()
    m.tick()
    m.jump(111)
    claim(m)
    m.tick(3)
    assert m.calls == [] and m.status(0)["doing"] == "waiting"
    assert "Wolf" in m.status(0)["why"] and m.status(0)["idle_s"] == 120
    m.host.hold(0, "sticky", "wolf")
    m.host.hold(1, "sticky", "wolf")
    m.tick()
    # the other two were idle all the time and need no two minutes more
    assert m.calls == ["start 2: mine fake", "start 3: mine fake"]
    assert [m.status(n)["doing"] for n in (0, 1)] == ["used", "used"]


def test_a_start_still_queued_when_wolf_comes(m):
    m.begin()
    m.tick()
    m.jump(117)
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
    m.tick(35)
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
    assert m.controller.cards[0].idle_since == m.now  # two minutes from here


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
    m.jump(117)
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
    m.jump(117)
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
    assert due.calls == ["start 0: mine fake"]  # without two more minutes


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
    due.jump(117)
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
    due.jump(114)
    due.tick()
    assert due.calls == []
    due.tick()
    assert due.calls == ["start 0: test residue"]


def test_a_test_that_cannot_run_alerts_and_waits(due):
    for _ in range(3):
        due.ends(0, 12)
        due.tick()
        due.jump(117)
        due.tick()
    assert len(due.calls) == 2 and len(due.sent) == 1
    due.jump(1674)
    due.tick()  # 1797 s after the third one
    assert len(due.calls) == 2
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
        m.jump(117)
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
        m.jump(117)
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
        m.jump(117)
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
        m.jump(117)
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
    m.jump(108)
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
        m.jump(117)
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


@pytest.mark.parametrize(
    "what", ["net", "socket", "journal 0", "journal 1", "start", "kept"]
)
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
    if what.startswith("journal"):
        m.unit(controller.JOURNAL[int(what[-1])])["ActiveState"] = "failed"
    m.tick()
    assert m.residue(0) == "none\n"
    for _ in range(2):
        m.jump(600)
        m.tick(2)
    m.tick()
    assert m.controller.cards[0].fails == 3
    assert len(m.sent) == 1 and "does not start" in m.sent[0][1]


# Controller: a service of the host that a drop-in binds the miners to

NEED = "example.service"


def shows(m):
    return [argv for argv in m.commands if argv[1] == "show"]


def logged(capsys):
    """The log lines since the last call."""
    return capsys.readouterr().err.splitlines()


def never_ran(m, state, ran_before=False):
    """The miner of card 0 is bound to a service of the host that is in `state`, and its
    start ends as in left_up(): in a unit that systemd has never run, as after a boot,
    or in one that still shows its run before."""
    if ran_before:
        m.miner(0).update(
            ActiveState="failed",
            InvocationID="5" * 32,
            ExecMainCode="1",
            ExecMainStatus="1",
        )
    m.bound = {0: NEED}
    if state == "not shown":
        m.unshown = {NEED}
    else:
        m.unit(NEED)["ActiveState"] = state
    left_up(m)


def next_try(m):
    """From the tick that saw a start of left_up() end: the controller's ask ends the
    network, the next start comes two unused minutes later, and its end is seen."""
    m.tick(5)
    assert m.network(0)["ActiveState"] == "inactive"
    m.jump(102)
    m.tick(2)


def test_without_such_a_service_the_command_has_only_three_more_properties(m):
    m.begin()
    m.tick(2)
    names = []
    for n in range(4):
        names += [miner_unit(n), f"wangcoin-net@{n}.service"]
        names += [f"wangcoin-fwd-*@{n}.socket"]
    keys = "Id,ActiveState,Job,InvocationID,ExecMainCode,ExecMainStatus,Result"
    keys += ",Requires,Requisite,BindsTo"
    command = ("systemctl", "show", "-p", keys, *names, *controller.JOURNAL)
    assert shows(m) == [command] * 3


def test_such_a_service_is_asked_about_from_the_next_tick_on(m):
    m.bound = dict.fromkeys(LETTERS, NEED)
    m.begin()
    m.tick(2)
    first, *later = shows(m)
    assert NEED not in first and later == [(*first, NEED)] * 2  # once for all cards
    m.bound = {}
    m.tick(2)
    assert shows(m)[-1] == first  # and no longer, once no unit names it


def test_only_services_that_are_not_wangcoins_own_are_asked_about(m):
    """And none whose name systemctl could take for an option or a pattern."""
    learned = ("D:e_.f.service", "a.service", rf"b\x2dc@{1}.service")
    no_services = ["-.mount", "x.target", "wangcoin.slice", controller.JOURNAL[0]]
    no_services += ["x.mount", "x.slice", "x.socket"]
    odd = ["-x.service", "--all.service", "y*.service", "z?.service", "[w].service"]
    odd += ["u;t.service", "\u00fc.service", "[v.service", "s.service*", '"-q.service"']
    # As systemctl shows a name that has a backslash: in quotes, the backslash doubled.
    shown = '"' + learned[2].replace("\\", "\\\\") + '"'
    m.miner(0)["Requires"] = " ".join([*no_services, learned[1]])
    m.miner(0)["Requisite"] = " ".join([*odd, shown])
    m.bound = {0: f"wangcoin-market.service {learned[0]}"}
    m.begin()
    m.tick(2)
    first, *later = shows(m)
    assert later == [(*first, *learned)] * 2


@pytest.mark.parametrize("ran_before", [False, True])
@pytest.mark.parametrize("state", ["failed", "activating", "inactive", "deactivating"])
def test_a_start_that_never_ran_while_its_host_service_is_not_up(
    m, capsys, state, ran_before
):
    never_ran(m, state, ran_before)
    lines = logged(capsys)
    assert f"card 0: its start never ran: {NEED} is {state}" in lines
    assert "card 0: `mine fake` ended with 257" in lines
    card = m.controller.cards[0]
    assert (card.fails, card.kept_out) == (0, 1)


@pytest.mark.parametrize(
    "why", ["not shown", "one not shown", "its network", "not queued", "it was run"]
)
def test_a_start_that_something_else_may_have_kept_out_counts_as_a_failure(
    m, capsys, why
):
    """The host's service is not up either, or nobody knows. The card then waits longer
    after the third one, as after any failure."""
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "failed"
    if why == "not shown":
        m.unshown = {NEED}
    if why == "one not shown":
        m.bound = {0: f"{NEED} other.service"}
        m.unshown = {"other.service"}
    if why == "its network":
        m.start = lambda minor: m.network(0).update(ActiveState="failed")
    if why == "it was run":  # and failed before it had a process
        run = {"ActiveState": "failed", "InvocationID": "7" * 32}
        m.start = lambda minor: m.miner(0).update(run)
    if why == "not queued":
        m.failing = {"start"}
    m.decide(cards=[0])
    m.unmet = {0}
    m.begin()
    m.tick()
    m.jump(117)
    m.tick(2)
    state = "not shown" if why == "not shown" else "failed"
    lines = logged(capsys)
    assert any(f"its start never ran: {NEED} is {state}" in line for line in lines)
    assert "card 0: `mine fake` ended with 256" in lines
    card = m.controller.cards[0]
    assert (card.fails, card.kept_out) == (1, 0)


@pytest.mark.parametrize("ran_before, code", [(False, 0), (True, 256)])
def test_with_its_host_service_up_such_a_start_counts_as_without_one(
    m, capsys, ran_before, code
):
    never_ran(m, "active", ran_before)
    lines = logged(capsys)
    assert f"card 0: `mine fake` ended with {code}" in lines
    assert not any("never ran" in line for line in lines)


@pytest.mark.parametrize("down, up", [(NEED, "other.service"), ("other.service", NEED)])
def test_one_of_two_host_services_that_is_not_up_is_enough(m, capsys, down, up):
    """And the log line names only that one."""
    m.bound = {0: f"{NEED} other.service"}
    m.unit(down)["ActiveState"] = "failed"
    m.unit(up)["ActiveState"] = "active"
    left_up(m)
    lines = logged(capsys)
    assert f"card 0: its start never ran: {down} is failed" in lines
    assert "card 0: `mine fake` ended with 257" in lines


def test_without_its_permit_such_a_start_stays_a_refusal(m, capsys):
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "failed"
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.start = lambda minor: (m.p.run / f"permit/{minor}").unlink()
    m.jump(117)
    m.tick(2)
    lines = logged(capsys)
    assert "card 0: `mine fake` ended with 77" in lines
    assert not any("never ran" in line for line in lines)
    assert m.controller.cards[0].fails == 0


@pytest.mark.parametrize("status, code", [(1, 1), ("KILL", -9)])
def test_a_miner_that_ran_ends_with_its_own_status_whatever_that_service_does(
    m, capsys, status, code
):
    m.bound = dict.fromkeys(LETTERS, NEED)
    m.unit(NEED)["ActiveState"] = "active"
    m.until_mining()
    m.unit(NEED)["ActiveState"] = "failed"
    m.ends(0, status)
    m.tick()
    lines = logged(capsys)
    assert f"card 0: `mine fake` ended with {code}" in lines
    assert not any("never ran" in line for line in lines)


def test_a_miner_that_was_seen_running_ends_with_0_whatever_that_service_does(
    m, capsys
):
    """Systemd has then forgotten the unit, as it has one that never ran. The controller
    has seen the miner in its cgroup: so this is a run that ended with 0."""
    m.bound = dict.fromkeys(LETTERS, NEED)
    m.unit(NEED)["ActiveState"] = "active"
    m.until_mining()
    m.tick()  # sees the miners in their cgroups
    m.unit(NEED)["ActiveState"] = "failed"
    m.ends(0, 0)
    m.tick()
    lines = logged(capsys)
    assert "card 0: `mine fake` ended with 0" in lines
    assert not any("never ran" in line for line in lines)


def test_what_another_unit_than_a_miners_requires_is_not_asked_about(m):
    m.network(0)["Requires"] = m.unit(controller.JOURNAL[0])["BindsTo"] = NEED
    m.begin()
    m.tick(3)
    assert not any(NEED in argv for argv in shows(m))


def test_a_miner_that_was_seen_has_run_even_if_its_start_seemed_to_fail(m, capsys):
    """A start command can end with an error after systemd has taken it. Systemd
    forgets a run that ended with 0: what was seen tells it from a start that never
    ran."""
    m.decide(cards=[0])
    m.begin()
    m.tick()
    real = m.run

    def lost(argv, **more):
        done = real(argv, **more)
        if argv[1] == "start":
            return SimpleNamespace(returncode=1, stdout="", stderr="no answer")
        return done

    m.run = lost
    m.jump(600)
    m.tick(2)  # the start, and a tick that sees the miner
    assert m.pids[0] and not m.controller.queued[0]
    m.run = real
    m.ends(0, 0)
    m.tick()
    assert "card 0: `mine fake` ended with 0" in logged(capsys)


def test_a_miner_whose_unit_was_shown_running_has_run(m, capsys):
    """Its unit was active in a new invocation, and its cgroup, read a moment later,
    was empty already."""
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "active"
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(600)
    m.tick()  # the start
    assert m.pids[0]
    real = m.run

    def ends_after_show(argv, **more):
        done = real(argv, **more)
        if argv[1] == "show" and m.pids.get(0):
            m.ends(0, 0)
        return done

    m.run = ends_after_show
    m.tick()
    m.run = real
    m.unit(NEED)["ActiveState"] = "failed"
    m.tick()
    assert "card 0: `mine fake` ended with 0" in logged(capsys)


def test_a_miner_whose_unit_was_shown_ending_after_a_run_has_run(m, capsys):
    """Its main process had ended with 0 in a new invocation, the unit was not at rest
    yet, and the cgroup was empty: that is all that was ever shown of it."""
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "active"
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(600)
    m.start = lambda minor: None  # so that the unit is first shown in the next tick
    m.tick()
    m.miner(0).update(
        ActiveState="deactivating",
        InvocationID="7" * 32,
        ExecMainCode="1",
        ExecMainStatus="0",
    )
    m.tick()
    del m.units[miner_unit(0)]  # systemd forgets it
    m.unit(NEED)["ActiveState"] = "failed"
    m.tick()
    assert "card 0: `mine fake` ended with 0" in logged(capsys)


def test_a_miner_that_was_only_seen_in_its_cgroup_has_run(m, capsys):
    """In a tick in which systemd showed nothing."""
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "active"
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(600)
    m.tick()  # the start
    assert m.pids[0]
    m.failing = {"show"}
    m.tick()  # sees the miner in its cgroup, and nothing of its unit
    m.failing = set()
    m.ends(0, 0)
    m.unit(NEED)["ActiveState"] = "failed"
    m.tick()
    assert "card 0: `mine fake` ended with 0" in logged(capsys)


def test_a_unit_that_was_only_shown_starting_has_not_run(m, capsys):
    """A new invocation alone is no run: its main process was not there yet."""
    m.bound = {0: NEED}
    m.unit(NEED)["ActiveState"] = "active"
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(600)
    m.start = lambda minor: None  # so that the unit is first shown in the next tick
    m.tick()
    m.miner(0).update(ActiveState="activating", InvocationID="7" * 32)
    m.tick()
    del m.units[miner_unit(0)]  # systemd forgets it
    m.unit(NEED)["ActiveState"] = "failed"
    m.tick()
    assert "card 0: `mine fake` ended with 257" in logged(capsys)


@pytest.mark.parametrize("kind", ["network", "socket"])
def test_what_another_card_needs_does_not_count_for_a_card(m, capsys, kind):
    """Card 1's failed network or forwarder is not why card 0's start never ran."""
    name = {
        "network": f"wangcoin-net@{1}.service",
        "socket": f"wangcoin-fwd-pool@{1}.socket",
    }
    m.unit(name[kind])["ActiveState"] = "failed"
    left_up(m)
    assert "card 0: `mine fake` ended with 0" in logged(capsys)


def test_each_card_has_host_services_of_its_own(m):
    other = "other.service"
    m.bound = {0: NEED, 1: other}
    m.begin()
    m.tick(2)
    assert NEED in shows(m)[-1] and other in shows(m)[-1]
    m.bound = {1: other}
    m.tick(2)
    assert NEED not in shows(m)[-1] and other in shows(m)[-1]


def test_each_card_says_once_what_keeps_its_start_from_running(m, capsys):
    m.bound = {0: NEED, 1: NEED}
    m.unit(NEED)["ActiveState"] = "failed"
    m.decide(cards=[0, 1])
    m.unmet = {0, 1}
    m.begin()
    m.tick()
    m.jump(117)
    m.tick(2)  # the starts, and their end
    next_try(m)
    assert [m.controller.cards[n].kept_out for n in (0, 1)] == [2, 2]
    lines = logged(capsys)
    for n in (0, 1):
        assert lines.count(f"card {n}: its start never ran: {NEED} is failed") == 1


def test_a_miner_that_was_never_seen_counts_as_kept_out_while_that_service_is_down(
    m, capsys
):
    """Even if it ran and ended with 0 within a tick: systemd has forgotten it, and
    nothing here can tell."""
    m.bound = {0: NEED}
    m.decide(cards=[0])
    m.begin()
    m.tick()
    m.jump(600)
    m.tick()  # the start
    assert m.pids[0]
    m.ends(0, 0)  # before any tick has seen it
    m.unit(NEED)["ActiveState"] = "failed"
    m.tick()
    assert "card 0: `mine fake` ended with 257" in logged(capsys)
    assert m.controller.cards[0].kept_out == 1


@pytest.mark.parametrize("need", [NEED, f"x-wangcoin-net@{0}.service"])
def test_the_host_service_of_one_card_does_not_count_for_another(m, capsys, need):
    """Nor as that card's own network, with whose name its name ends."""
    m.bound = {1: need}
    m.unit(need)["ActiveState"] = "failed"
    left_up(m)
    assert need in shows(m)[-1]
    lines = logged(capsys)
    assert "card 0: `mine fake` ended with 0" in lines
    assert not any("never ran" in line for line in lines)


@pytest.mark.parametrize("state", ["activating", "failed"])
def test_the_third_start_that_such_a_service_keeps_from_running_alerts(m, state):
    """After a boot systemd has never run the miner's unit: by that unit alone, such a
    start cannot be told from a run that ended with 0."""
    never_ran(m, state)
    for kept_out in (2, 3):
        next_try(m)
        assert m.controller.cards[0].kept_out == kept_out
    assert m.calls == ["stop 0: no permit", "start 0: mine fake"] * 2
    assert m.sent == []
    m.tick()
    ((_, text),) = m.sent
    assert text == (
        f"no miner starts on card 0, maybe on others: {NEED} is {state}. "
        "The next tries come by themselves."
    )


def test_one_alert_for_all_cards_that_a_service_of_the_host_keeps_out(m):
    m.bound = {**dict.fromkeys((0, 1), NEED), 2: "other.service"}
    for name in (NEED, "other.service"):
        m.unit(name)["ActiveState"] = "failed"
    m.unmet = {0, 1, 2}
    m.begin()
    m.tick()
    m.jump(117)
    m.tick(2)
    for _ in range(4):
        next_try(m)
    m.tick(4)
    texts = [text for _, text in m.sent]
    assert len(texts) == 2 and NEED in texts[0] and "other.service" in texts[1]


def test_that_alert_comes_once_a_day(m):
    never_ran(m, "failed")
    for _ in range(735):  # 123 s each: 25 hours
        m.decide(cards=[0])
        next_try(m)
    m.tick()
    texts = [text for _, text in m.sent if NEED in text]
    assert len(texts) == 2


def test_mining_goes_on_with_the_next_try_once_such_a_service_is_up_again(m):
    """However long it was down."""
    never_ran(m, "activating")
    for _ in range(20):
        m.decide(cards=[0])
        next_try(m)
    assert m.controller.cards[0].kept_out == 21
    m.unit(NEED)["ActiveState"] = "active"
    m.unmet = set()
    m.tick(5)
    m.jump(102)
    m.tick()
    assert m.pids[0]


def test_a_kept_out_start_that_is_not_counted_does_not_alert(m):
    """Somebody uses the card when the end of the third one is seen."""
    never_ran(m, "failed")
    next_try(m)
    m.tick(5)
    m.jump(102)
    m.tick()  # the third start
    m.host.cgroup("/user.slice/job.scope", True)
    m.host.hold(0, target="/user.slice/job.scope")
    m.tick(3)
    assert not m.controller.cards[0].running
    assert m.controller.cards[0].kept_out == 2 and m.sent == []


def test_status_says_what_kept_the_last_start_out(m):
    never_ran(m, "activating")
    why = m.status(0)["why"]
    assert why.startswith("unused for ")
    assert why.endswith(f" of 120 s; its last start never ran: {NEED} is activating")


def test_one_log_line_names_the_card_the_service_and_its_state(m, capsys):
    """Not again for the next start while that state is the same."""
    line = f"card 0: its start never ran: {NEED} is "
    never_ran(m, "activating")
    assert logged(capsys).count(line + "activating") == 1
    next_try(m)
    assert m.controller.cards[0].kept_out == 2
    assert not any(NEED in text for text in logged(capsys))
    m.unit(NEED)["ActiveState"] = "failed"  # systemd has given up
    next_try(m)
    assert logged(capsys).count(line + "failed") == 1


def test_that_line_comes_again_after_a_start_that_the_service_did_not_keep_out(
    m, capsys
):
    """Also one that never ran, with the service up at that time."""
    line = f"card 0: its start never ran: {NEED} is failed"
    never_ran(m, "failed")
    assert logged(capsys).count(line) == 1
    m.unit(NEED)["ActiveState"] = "active"
    next_try(m)
    assert not any(NEED in text for text in logged(capsys))
    m.unit(NEED)["ActiveState"] = "failed"
    next_try(m)
    assert logged(capsys).count(line) == 1


def test_that_line_comes_again_after_a_run(m, capsys):
    line = f"card 0: its start never ran: {NEED} is failed"
    never_ran(m, "failed")
    assert line in logged(capsys)
    m.unmet = set()
    m.tick(5)
    m.jump(102)
    m.tick()
    assert m.pids[0]
    m.tick()  # sees the miner in its cgroup
    m.ends(0, 0)
    m.tick()
    m.unmet = {0}
    m.jump(117)
    m.tick(2)
    assert m.calls[-1] == "start 0: mine fake" and not m.controller.cards[0].running
    lines = logged(capsys)
    assert "card 0: `mine fake` ended with 0" in lines  # the run that was seen
    assert "card 0: `mine fake` ended with 257" in lines  # the next start was not
    assert lines.count(line) == 1


def test_that_line_comes_again_after_a_start_without_its_permit(m, capsys):
    """With the service up at that time."""
    line = f"card 0: its start never ran: {NEED} is failed"
    never_ran(m, "failed")
    assert logged(capsys).count(line) == 1
    m.unit(NEED)["ActiveState"] = "active"
    real = m.start
    m.start = lambda minor: (m.p.run / f"permit/{minor}").unlink()
    next_try(m)
    assert "card 0: `mine fake` ended with 77" in logged(capsys)
    m.unit(NEED)["ActiveState"] = "failed"
    m.start = real
    next_try(m)
    assert logged(capsys).count(line) == 1


def test_a_failed_show_keeps_what_was_learned(m):
    m.bound = {0: NEED}
    m.begin()
    m.tick()
    m.failing = {"show"}
    assert m.controller._show() == {}  # and nothing of the tick before
    m.tick(3)
    m.failing = set()
    m.tick()
    assert [NEED in argv for argv in shows(m)] == [False] + [True] * 6


def test_a_show_that_prints_no_miner_unit_leaves_nothing_learned_for_its_card(m):
    m.bound = {0: NEED}
    m.begin()
    m.tick()
    m.unshown = {miner_unit(0)}
    m.tick(2)
    assert [NEED in argv for argv in shows(m)] == [False, True, True, False]


# Controller: power supplies


def warmed_up(m):
    """Starts the controller and lets two idle minutes pass, tick by tick, and then the
    time after which it knows what the first miners draw."""
    m.begin()
    m.tick(42 + READINGS + 1)
    m.calls.clear()


def ticks_until(m, what, limit=20) -> int:
    for count in range(limit + 1):
        if what():
            return count
        m.tick()
    raise AssertionError(f"not within {limit} ticks: {m.calls}")


def supply_of(m, name="left") -> dict:
    return {s["name"]: s for s in m.status()["supplies"]}[name]


def test_nobody_watches_the_power_with_an_empty_list(m):
    m.until_mining()
    assert m.readers == [] and m.status()["supplies"] == []


def test_a_supply_is_read_in_every_tick(m):
    m.supply("left", 1200, 0, 1, base=130)
    m.supply("right", 1000, 2, 3)
    m.begin()
    assert supply_of(m)["load"] is None
    m.tick(5)
    assert len(m.readers) == 2 * 6
    left, right = m.status()["supplies"]
    assert left == {"name": "left", "watts": 1200, "load": 170, "cards": [0, 1]} | {
        "why": None
    }
    assert right["load"] == 140 and right["cards"] == [2, 3]


def test_a_load_over_the_limit_stops_the_miner_that_draws_most(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    m.draws = {0: 300, 1: 340, 2: 345, 3: 300}
    warmed_up(m)
    assert m.mined() == [0, 1, 2, 3]
    m.base["left"] = 600  # 1240 in all: somebody's job on the processor
    assert ticks_until(m, lambda: m.calls) == 2  # read in one tick, judged in the next
    assert m.calls == ["stop 1: no permit"] and m.mined() == [0, 2, 3]
    assert m.controller.cards[1].fails == 0
    assert m.sent == []  # what it is for: nothing to report


@pytest.mark.parametrize("before, now", [(340, 60), (60, 340)])
def test_the_draw_of_now_decides(m, before, now):
    m.supply("left", 1200, 0, 1)
    m.draws = {0: before, 1: 300, 2: 0, 3: 0}
    warmed_up(m)
    m.draws[0] = now
    m.tick(2)
    m.base["left"] = 910 - now  # 1210
    ticks_until(m, lambda: m.calls)
    assert m.calls == [f"stop {int(now < 300)}: no permit"]


def test_the_next_one_only_if_the_load_stays_too_high(m):
    m.supply("left", 1200, 0, 1, 2)
    m.draws = {0: 300, 1: 340, 2: 320}
    warmed_up(m)
    m.base["left"] = 360  # 1320
    ticks_until(m, lambda: m.calls)
    m.tick(20)
    assert m.mined() == [0, 2]  # the first was enough
    m.base["left"] = 600  # 1240 with the two that are left
    ticks_until(m, lambda: len(m.calls) == 2)
    m.base["left"] = 950  # 1290 with one
    assert 3 <= ticks_until(m, lambda: len(m.calls) == 3) <= 6
    assert [call[:6] for call in m.calls] == ["stop 1", "stop 2", "stop 0"]


def test_a_stopped_miners_load_has_time_to_fall(m):
    m.supply("left", 1200, 0, 1, 2)
    warmed_up(m)
    m.base["left"] = 400  # 1300
    ticks_until(m, lambda: m.calls)
    m.base["left"] += 300  # the card still draws that much
    m.tick()
    m.base["left"] -= 300
    m.tick(20)
    assert len(m.calls) == 1


def test_one_high_reading_stops_one_miner(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.base["left"] = 650  # 1250 instead of 700
    m.tick()
    m.base["left"] = 100
    m.tick(5)
    assert len(m.calls) == 1 and len(m.mined()) == 1


def test_a_reading_counts_once(m):
    m.supply("left", 1200, 0, 1, 2)
    warmed_up(m)
    m.base["left"] = 400  # 1300
    ticks_until(m, lambda: m.calls)
    m.base["left"] += 300  # the card still draws that much
    m.tick()
    m.base["left"] -= 300
    m.sensor["left"] = {"status": 1}  # the first one that would show the lower load
    m.tick()
    m.sensor.clear()
    m.tick(20)
    assert len(m.calls) == 1


def test_a_load_that_goes_up_and_down_starts_nothing(m):
    """On average there is room, but the next high reading would stop the miner."""
    m.supply("left", 1000, 0)
    m.begin()
    for n in range(300):
        m.base["left"] = 100 if n % 4 else 900
        m.tick()
    assert "left" in m.status(0)["why"] and 0 not in m.mined()
    m.base["left"] = 100
    m.tick(5)
    assert 0 in m.mined()


def test_far_above_the_limit_stops_all_miners_of_that_supply(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.base["left"] = 800  # 1400: more than 15 % too much
    assert ticks_until(m, lambda: m.calls) == 2
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    assert m.mined() == [2, 3]


def test_far_above_the_limit_right_after_a_stop(m):
    m.supply("left", 1200, 0, 1, 2)
    warmed_up(m)
    m.base["left"] = 350  # 1250
    ticks_until(m, lambda: m.calls)
    m.base["left"] = 1000  # 1620 with the two that are left
    m.tick(2)
    assert m.mined() == []


def test_a_supply_that_others_overload(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.base["left"] = 1190
    m.tick(3)
    assert m.mined() == [] and m.sent == []  # the last reading is from before that
    m.tick(400)
    [(_, text)] = m.sent
    assert "left was at 1230 W of 1200 W" in text and "no miner" in text
    assert "no room" in m.status(0)["why"] and m.status()["used"][CARD_0] is None


def test_a_miner_on_another_supply_gives_way_too(m):
    """It draws from this one through its slot. Only without any is it others' work."""
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.host.hold(0, "sticky", "wolf")
    m.host.hold(1, "sticky", "wolf")
    m.tick(6)
    m.calls.clear()
    m.draws[3] = 340.0
    m.tick(6)
    m.base["left"] = 1500  # far above, but these two are not the ones to blame for that
    ticks_until(m, lambda: m.calls)
    assert m.mined() == [2]
    m.tick(4)
    assert m.mined() == [] and m.sent == []
    m.tick(8)
    [(_, text)] = m.sent
    assert "no miner runs" in text


def test_a_start_needs_room_on_the_other_supply_too(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3, base=1090)  # 1130 with two unused cards: 70 are left
    warmed_up(m)
    assert m.mined() == [] and "right has no room" in m.status(0)["why"]
    assert "1205 W" in m.status(0)["why"]
    m.base["right"] = 1080
    m.draws[0] = m.draws[1] = 350.0  # their limit
    ticks_until(m, lambda: m.calls)
    m.tick(2)
    assert m.mined() == [0]  # what that takes there is not in the readings yet
    m.tick(6)
    assert m.mined() == [0, 1]


def test_the_other_supply_has_to_be_known(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    m.sensor["right"] = {"status": 1}
    warmed_up(m)
    assert m.mined() == [] and "right cannot be read" in m.status(0)["why"]


def test_the_miners_own_load_is_not_that_of_others(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.base["left"] = 1190
    m.tick(2)
    m.base["left"] = 1140  # below the limit as soon as both miners have gone
    m.tick(20)
    assert m.mined() == [] and m.sent == []


def test_miners_start_as_far_as_the_supply_allows(m):
    # 100 W, 2 miners at 300 W and 2 unused cards at 20 W: 740 + 2 * 50 + 350
    m.supply("left", 1190, 0, 1, 2, 3)
    warmed_up(m)
    assert m.mined() == [0, 1, 2]
    # They draw 300 W, but may take up to 350 W: no room for the fourth, however long.
    m.tick(300)
    assert m.calls == [] and m.mined() == [0, 1, 2]
    assert m.status(3)["doing"] == "waiting" and "left" in m.status(3)["why"]
    assert "1520 W" in m.status(3)["why"]  # 1020 + 3 * 50 + 350
    assert m.status()["used"][uuid(LETTERS[3])] is None
    m.host.hold(0, "sticky", "wolf")  # somebody takes one of the others
    m.tick(6)
    assert m.mined() == [1, 2, 3]


def test_the_draw_of_an_earlier_run_does_not_count(m):
    m.supply("left", 900, 0, 1)
    warmed_up(m)
    m.tick(5)
    assert m.mined() == [0, 1]
    m.decide(None)
    m.tick(READINGS + 2)  # the supply shows it, the next sample is still to come
    assert m.mined() == [] and supply_of(m)["load"] == 140
    m.base["left"] = 440  # 480 + 2 * 350: only one fits
    m.tick(READINGS + 1)
    m.decide()
    m.tick(4)
    assert m.mined() == [0]


def test_no_start_right_after_a_failed_sample(m):
    m.supply("left", 1200, 0, 1)
    hold_file = m.host.hold(1, "sticky", "wolf")
    warmed_up(m)
    hold_file.unlink()
    m.tick(39)
    m.sampler = {"status": 1}
    m.tick()
    m.sampler = {}
    m.tick()
    assert m.mined() == [0] and "no GPU sample" in m.status(1)["why"]
    m.tick()
    assert m.mined() == [0, 1]


def test_no_start_right_after_a_failed_reading(m):
    m.supply("left", 1200, 0, 1)
    hold_file = m.host.hold(1, "sticky", "wolf")
    warmed_up(m)
    hold_file.unlink()
    m.tick(39)
    m.sensor["left"] = {"status": 1}
    m.tick()
    m.sensor.clear()
    m.tick()
    assert m.mined() == [0] and "cannot be read" in m.status(1)["why"]
    m.tick()
    assert m.mined() == [0, 1]


@pytest.mark.parametrize("watts, mined", [(1160, [0, 1]), (1159, [0])])
def test_every_card_has_its_own_limit(m, watts, mined):
    # 100 W, a miner at 300 W of 420 W and an unused card at 20 W, of 620 W
    m.supply("left", watts, 0, 1)
    m.gpus[CARD_0]["limit"], m.gpus[CARD_1]["limit"] = 420.0, 620.0
    warmed_up(m)
    assert m.mined() == mined


def test_a_watt_too_few(m):
    m.supply("left", 1189, 0, 1, 2, 3)
    warmed_up(m)
    assert m.mined() == [0, 1]


def test_a_load_that_rises_while_the_next_card_waits(m):
    """The card's sensor can show it before the supply's: they are not read at once."""
    m.supply("left", 800, 0, 1, base=150)
    m.draws[0] = 30  # its miner is still getting ready
    warmed_up(m)
    assert m.mined() == [0]  # 200 + 320 + 350 = 870 with the other one
    m.draws[0], m.base["left"] = 340, 150 - 310
    m.tick()
    m.base["left"] = 150
    for _ in range(10):
        m.tick()
        assert m.mined() == [0]


def test_a_first_sample_that_is_ahead_of_the_load(m):
    m.supply("left", 900, 0, 1, base=300)
    m.begin()
    ticks_until(m, lambda: m.mined() == [0], 210)  # 340 + 2 * 350 with the other one
    m.base["left"] -= 280  # the supply does not show the miner's 280 W yet
    m.tick()
    m.base["left"] += 280
    m.tick(20)
    assert m.mined() == [0]


def test_after_a_stop_for_power_the_two_minutes_begin_anew(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.base["left"] = 650
    ticks_until(m, lambda: m.calls)
    m.base["left"] = 100
    m.tick()
    [minor] = {0, 1} - set(m.mined())
    status = m.status(minor)
    assert status["doing"] == "waiting" and status["why"].startswith("unused for 3 of")
    assert "power supply left was at 1250 W of 1200 W" in status["why"]
    assert m.status()["used"][uuid(LETTERS[minor])] is None  # it is free for others
    m.tick(38)
    assert len(m.mined()) == 1
    m.tick(2)
    assert m.mined() == [0, 1] and "1250" not in m.status(minor)["why"]


def test_a_job_on_the_card_makes_the_stop_before_it_old(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.base["left"] = 1000
    ticks_until(m, lambda: m.calls)
    m.base["left"] = 100
    hold_file = m.host.hold(0, "sticky", "wolf")
    m.tick()
    hold_file.unlink()
    m.tick()
    assert m.status(0)["why"] == "unused for 0 of 120 s"
    assert "power supply left" in m.status(1)["why"]


def test_no_start_before_the_supply_has_been_read_for_twelve_seconds(m):
    m.supply("left", 1200, 0, 1, 2, 3)
    m.sensor["left"] = {"status": 1}
    m.begin()
    m.tick(202)
    assert m.calls == []
    m.sensor.clear()
    m.tick(READINGS)
    assert m.calls == [] and "not known yet" in m.status(0)["why"]
    m.tick()
    assert m.mined() == [0, 1]


def unread(m, ticks, name="left"):
    """The sensor fails until the controller has seen for so many ticks that the supply
    cannot be read; the first of them is the one with the second miss. The reader that
    the last of them starts still fails: so does the reading of the next tick, and the
    one after it is good again."""
    m.sensor[name] = {"status": 1}
    m.tick(3 + ticks - 1)
    del m.sensor[name]


BAD_SENSORS = [
    {"status": 1, "output": ""},  # the supply does not answer the driver
    {"output": ""},
    {"output": "N/A\n"},
    {"output": "0\n"},  # this host runs on it
    {"output": "-5000000\n"},
]


@pytest.mark.parametrize("bad", BAD_SENSORS)
def test_a_supply_that_cannot_be_read(m, bad):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.sensor["left"] = bad
    m.tick(2)  # the first bad reading is in
    assert m.calls == [] and supply_of(m)["why"] is None
    m.tick()
    # Those on the other one draw from it, too, through their slots.
    assert m.calls == [f"stop {minor}: no permit" for minor in range(4)]
    assert supply_of(m)["load"] is None and supply_of(m)["why"]
    m.tick(400)
    assert m.mined() == []
    assert "left cannot be read" in m.status(0)["why"]
    assert m.status()["used"][CARD_0] is None
    [(_, text)] = m.sent
    assert "left" in text and "Nothing is mined" in text
    m.sensor.clear()
    m.tick(6)
    assert m.mined() == [0, 1, 2, 3]  # unused for long enough


def test_one_reading_that_fails(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    for _ in range(5):
        m.sensor["left"] = {"status": 1}
        m.tick()
        m.sensor.clear()
        m.tick()
    assert m.calls == [] and m.sent == []
    m.base["left"] = 650  # nor does it hide a load that is too high
    for _ in range(4):
        m.sensor["left"] = {"status": 1}
        m.tick()
        m.sensor.clear()
        m.tick()
    assert len(m.calls) == 1


@pytest.mark.parametrize("unkillable", [True, False])
def test_a_supply_that_hangs(m, unkillable):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.watchdog.clear()
    m.sensor["left"] = {"hangs": True, "unkillable": unkillable}
    before, count = m.now, len(m.readers)
    m.tick(5)
    assert m.now == before + 15 and len(m.watchdog) == 5  # no tick has waited
    assert m.readers[count].killed and m.mined() == []
    assert len(m.sent) == 1
    m.tick(20)
    if unkillable:  # never two that hang
        assert len(m.readers) == count + 1


def test_after_a_supply_was_not_read_the_two_minutes_do_not_begin_anew(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    idle = {n: card.idle_since for n, card in m.controller.cards.items()}
    unread(m, 10)
    assert m.calls == [f"stop {minor}: no permit" for minor in range(4)]
    assert m.mined() == [] and "left cannot be read" in m.status(3)["why"]
    assert idle == {n: card.idle_since for n, card in m.controller.cards.items()}
    m.calls.clear()
    m.tick(1 + READINGS - 1)
    assert m.calls == []  # one reading too few
    m.tick()
    assert m.mined() == [0, 1, 2, 3]


def test_the_second_time_in_ten_minutes_the_cards_wait(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    unread(m, 5)
    m.tick(1 + READINGS)
    assert m.mined() == [0, 1]
    m.tick(CALM_S // 3 - 5 - 1 - READINGS - 3)  # 597 s after that stop
    m.calls.clear()
    unread(m, 1)
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    m.tick(READINGS + 2)
    status = m.status(0)
    assert m.mined() == [] and status["why"].startswith("unused for")
    assert "left cannot be read" in status["why"]
    m.tick(39 - READINGS - 2)
    assert m.mined() == [] and m.status(0)["idle_s"] == 117
    m.tick()
    assert m.mined() == [0, 1]  # two minutes after that stop


def test_ten_minutes_after_the_first_time_it_is_the_first_time_again(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    unread(m, 5)
    m.tick(1 + READINGS)
    m.tick(CALM_S // 3 - 5 - 1 - READINGS - 2)  # 600 s after that stop
    m.calls.clear()
    unread(m, 1)
    cards = m.controller.cards
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"] and m.mined() == []
    assert {cards[0].spared_at, cards[1].spared_at} == {m.now}
    m.tick(1 + READINGS)
    assert m.mined() == [0, 1]


def test_each_card_has_its_own_first_time(m):
    m.supply("left", 1200, 0, 1)
    hold_file = m.host.hold(1, "sticky", "wolf")
    warmed_up(m)
    hold_file.unlink()
    m.tick(30)  # card 1 has been unused for almost two minutes
    assert m.mined() == [0]
    unread(m, 2)  # the first time for card 0
    m.tick(1 + READINGS)
    ticks_until(m, lambda: m.mined() == [0, 1], limit=6)
    m.tick(20)
    m.calls.clear()
    unread(m, 2)  # again for card 0, but the first time for card 1
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    m.tick(1 + READINGS)
    assert m.mined() == [1] and m.status(0)["why"].startswith("unused for")


@pytest.mark.parametrize("what", ["restart", "foreign", "profile"])
def test_a_miner_that_had_to_stop_anyway_is_not_spared(m, what):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    if what == "restart":
        m.decide(restart={"1": 1})
    elif what == "foreign":
        (m.p.run / "permit/1").write_text("mine another\n")
    else:
        m.decide(cards=[0])
    m.tick()  # the supply cannot be read, and card 1 has another reason to stop
    cards = m.controller.cards
    assert m.calls[:2] == ["stop 0: no permit", "stop 1: no permit"]
    assert cards[0].spared_at == m.now and cards[1].spared_at == float("-inf")
    assert cards[1].idle_since == m.now and m.controller.spared == {0}


def test_a_card_that_is_hot_too_has_to_wait_its_two_minutes(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    heat(m, 1, temp=90)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    assert m.calls == []
    m.tick()  # both stops in the same tick
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    assert m.controller.cards[0].spared_at == m.now and m.controller.spared == {0}
    assert m.controller.cards[1].spared_at == float("-inf")
    m.sensor.clear()
    heat(m, 1, temp=60)
    m.tick(READINGS + 3)
    why = m.status(1)["why"]
    assert m.mined() == [0] and why.startswith("unused for") and "88 C" in why


def test_a_card_that_somebody_uses_after_the_stop_has_to_wait_its_two_minutes(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(6)
    hold_file = m.host.hold(1, "sticky", "wolf")
    m.tick(2)
    hold_file.unlink()
    m.sensor.clear()
    m.tick(READINGS + 3)
    assert m.mined() == [0] and m.status(1)["why"].startswith("unused for")


def test_a_card_that_somebody_takes_while_its_miner_is_ending(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    assert m.controller.spared == {0, 1}
    m.host.hold(1, "sticky", "wolf")
    m.tick()
    assert m.controller.spared == {0} and m.controller.cards[1].idle_since is None


@pytest.mark.parametrize("end", [None, 1, 0, "KILL"])
def test_a_stop_that_systemd_refuses_spares_no_card(m, end):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.failing = {"stop"}
    unread(m, 1)
    cards, at = m.controller.cards, m.now
    assert m.mined() == [0, 1] and m.controller.spared == set()
    assert cards[0].idle_since == at and cards[1].idle_since == at
    assert {cards[0].spared_at, cards[1].spared_at} == {float("-inf")}
    if end is not None:
        m.ends(1, end)  # whatever its miner does before systemd takes the stop
    m.tick(2)
    m.failing = set()
    m.tick(1 + READINGS + 2)
    assert m.mined() == [] and m.status(1)["why"].startswith("unused for")
    assert cards[0].idle_since == at and cards[1].idle_since == at


@pytest.mark.parametrize("what", ["restart", "profile"])
def test_another_reason_that_comes_while_the_miner_is_ending(m, what):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    m.tick()
    cards = m.controller.cards
    assert m.controller.spared == {0, 1} and cards[1].idle_since < m.now - 120
    m.decide(restart={"1": 1}) if what == "restart" else m.decide(cards=[0])
    m.tick()  # card 1 has another reason for its stop now
    assert m.controller.spared == {0}
    assert cards[1].idle_since == m.now and cards[0].idle_since < m.now - 120
    m.stuck = set()
    m.decide()  # both cards may be mined on again
    m.tick(1 + READINGS + 2)
    assert m.mined() == [0] and m.status(1)["why"].startswith("unused for")


@pytest.mark.parametrize(
    "end,code",
    [
        (1, 1),
        (75, 75),
        ("shown", 0),
        (0, 77),
        ("TERM", -15),
        ("oom", 137),
        ("KILL", -9),
    ],
)
def test_a_miner_that_ends_while_its_spared_stop_is_under_way(m, capsys, end, code):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    cards = m.controller.cards
    assert m.controller.spared == {0, 1}
    idle = cards[1].idle_since
    if end == "shown":  # systemd still shows the run that has ended with 0
        m.miner(1).update(ActiveState="inactive", ExecMainCode="1", ExecMainStatus="0")
        m.miner(1)["Result"] = "success"
        m.populate(1)
    elif end == "oom":  # killed, but by the kernel for its memory
        m.ends(1, "KILL", "oom-kill")
    else:  # one that ended with 0 is forgotten at once: that looks like no permit
        m.ends(1, end)
    logged(capsys)
    m.tick()
    assert f"card 1: `mine fake` ended with {code}" in logged(capsys)
    assert m.controller.spared == {0}
    # Only a miner that was killed has ended as our stop ends it.
    assert cards[1].idle_since == (idle if end == "KILL" else m.now)
    m.stuck = set()
    m.tick(1 + READINGS + 2)
    assert m.mined() == ([0, 1] if end == "KILL" else [0])


def test_heat_that_comes_while_a_spared_stop_is_under_way(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    cards, idle = m.controller.cards, m.controller.cards[1].idle_since
    assert m.controller.spared == {0, 1}
    heat(m, 1, temp=90)
    ticks_until(m, lambda: 1 not in m.controller.spared)
    assert cards[1].idle_since == m.now and cards[0].idle_since == idle
    assert m.controller.spared == {0}


def test_a_test_that_ends_in_the_tick_of_the_stop_leaves_its_card_to_wait(m):
    m.supply("left", 1200, 0, 1)
    m.residue(0, f"{uuid('c')} 599.00 clean")  # card 0 needs its test of the memory
    m.decide(cards=[0])
    m.begin()
    ticks_until(m, lambda: m.calls, limit=210)
    assert m.calls == ["start 0: test residue"]
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    m.ends(0, 10)  # passed
    m.tick()
    card = m.controller.cards[0]
    assert card.idle_since == m.now and card.spared_at == float("-inf")
    del m.sensor["left"]
    m.tick(1 + READINGS + 2)
    assert m.mined() == [] and m.status(0)["why"].startswith("unused for")


def test_wolf_does_not_end_a_run_that_our_stop_has_already_emptied(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0}
    unread(m, 1)
    cards, idle = m.controller.cards, m.controller.cards[0].idle_since
    m.populate(0)  # its processes have gone, and systemd has not finished the unit
    m.miner(0)["Job"] = "9"
    wolf = claim(m)
    m.tick(2)
    assert m.controller.spared == {0} and cards[0].idle_since == idle
    m.host.hold(1, "sticky", "wolf")  # Wolf takes the other card
    m.stuck = set()
    m.miner(0)["Job"] = ""
    m.ends(0, "KILL")
    m.tick(READINGS + 3)
    assert wolf.exists() and m.mined() == [0]


def test_a_start_that_is_only_queued_is_taken_back_and_not_spared(m):
    m.supply("left", 1200, 0, 1)
    m.begin()
    m.tick(38)
    m.start = lambda minor: m.miner(minor).update(Job="7")
    ticks_until(m, lambda: m.permit(0))
    m.calls.clear()
    unread(m, 1)  # no miner had begun
    card = m.controller.cards[0]
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    assert card.spared_at == float("-inf") and card.idle_since == m.now
    assert m.controller.spared == set()


@pytest.mark.parametrize("state", ["deactivating", "queued", "empty"])
def test_a_run_that_is_ending_anyway_is_not_spared(m, state):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    if state == "deactivating":
        m.miner(1)["ActiveState"] = "deactivating"
    elif state == "queued":
        m.miner(1)["Job"] = "8"  # a stop that somebody else has asked systemd for
    else:
        real = m.run

        def ends_after_show(argv, **more):
            done = real(argv, **more)
            if argv[1] == "show" and m.pids.get(1):
                m.populate(1)  # shown running, and gone when its cgroup is read
            return done

        m.run = ends_after_show
    m.tick()  # the supply cannot be read
    cards = m.controller.cards
    assert cards[0].spared_at == m.now and cards[0].idle_since < m.now - 120
    assert cards[1].spared_at == float("-inf") and cards[1].idle_since == m.now
    assert m.controller.spared == {0}


def test_a_unit_whose_job_systemd_does_not_say_is_stopped_and_not_spared(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    del m.miner(1)["Job"]
    m.tick()
    cards = m.controller.cards
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    assert cards[0].spared_at == m.now and cards[1].spared_at == float("-inf")
    assert cards[1].idle_since == m.now


def test_a_unit_that_systemd_does_not_show_is_no_run_to_spare(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    m.failing = {"show"}
    m.tick()  # the supply cannot be read, and nobody says how the units are
    cards = m.controller.cards
    assert {cards[0].spared_at, cards[1].spared_at} == {float("-inf")}
    assert cards[0].idle_since == m.now and m.controller.spared == set()


def test_a_supply_a_little_above_its_limit_leaves_a_spared_stop_alone(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.stuck = {0, 2}
    unread(m, 2, "right")
    assert m.controller.spared == {0, 2}
    m.base["left"] = 950  # 1270 W with the miner that has not gone yet: not far above
    m.tick(4)
    assert m.controller.spared == {0, 2} and m.controller.renew == set()


def test_a_refused_retry_resets_only_the_spared_stops(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    m.decide(cards=[0])  # card 1 is not to be mined on any more: no halt, no new wait
    m.tick()
    cards, idle = m.controller.cards, m.controller.cards[1].idle_since
    assert m.calls == ["stop 1: no permit"] and idle < m.now - 120
    unread(m, 1)
    assert m.controller.spared == {0}
    m.failing = {"stop"}
    m.tick()
    assert m.controller.spared == set()
    assert cards[0].idle_since == m.now and cards[1].idle_since == idle


def test_a_stop_for_which_the_tick_has_no_time_left_spares_no_card(m, monkeypatch):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    real = controller.live_claims
    # After systemd has shown the units, the tick uses up its time for commands.
    monkeypatch.setattr(controller, "live_claims", lambda *a: m.jump(10) or real(*a))
    m.jump(3)
    at = m.now
    m.controller.tick()
    cards = m.controller.cards
    assert m.calls == [] and m.mined() == [0, 1] and m.controller.spared == set()
    assert cards[0].idle_since == at and cards[0].spared_at == float("-inf")
    monkeypatch.setattr(controller, "live_claims", real)
    m.tick()
    assert m.calls == ["stop 0: no permit", "stop 1: no permit"]
    assert cards[0].idle_since == at and cards[0].spared_at == float("-inf")


def test_a_retry_for_which_the_tick_has_no_time_left_ends_the_sparing(m, monkeypatch):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    cards, first = m.controller.cards, m.now
    assert m.controller.spared == {0, 1}
    m.calls.clear()
    real = controller.live_claims
    monkeypatch.setattr(controller, "live_claims", lambda *a: m.jump(10) or real(*a))
    m.jump(3)
    at = m.now
    m.controller.tick()
    assert m.calls == [] and m.controller.spared == set()
    assert cards[0].idle_since == at and cards[0].spared_at == first


def test_a_retry_that_systemd_refuses_ends_the_sparing(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0, 1}
    unread(m, 1)
    cards, first = m.controller.cards, m.now
    assert m.controller.spared == {0, 1}
    m.failing = {"stop"}
    m.tick()
    assert m.controller.spared == set() and cards[0].idle_since == m.now
    assert cards[0].spared_at == first  # that one was a spared stop while it lasted


def test_the_other_supply_within_ten_minutes(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    unread(m, 2)
    m.tick(1 + READINGS)
    assert m.mined() == [0, 1, 2, 3]
    m.tick(20)
    m.calls.clear()
    unread(m, 1, "right")
    assert m.calls == [f"stop {minor}: no permit" for minor in range(4)]
    m.tick(READINGS + 3)
    assert m.mined() == [] and m.status(0)["why"].startswith("unused for")


def test_a_card_that_somebody_takes_in_the_tick_of_the_stop_is_not_spared(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    hold_file = m.host.hold(1, "sticky", "wolf")
    m.tick()  # the supply cannot be read, and card 1 is used
    assert m.controller.cards[0].spared_at == m.now
    assert m.controller.cards[1].spared_at == float("-inf")
    assert m.controller.spared == {0}  # until the next tick sees that it has ended
    hold_file.unlink()
    m.tick()
    assert m.controller.spared == set()


def test_a_miner_that_has_just_ended_by_itself_is_not_spared(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    m.ends(1, 1)
    m.tick()
    assert m.controller.cards[0].spared_at == m.now
    assert m.controller.cards[1].spared_at == float("-inf")


def test_an_overload_in_the_same_tick_leaves_none_of_its_cards_spared(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.sensor["left"] = {"status": 1}
    m.tick()
    m.base["right"] = 900  # 1500 W with its two miners: far above
    m.tick(2)
    assert [call[:6] for call in m.calls] == ["stop 0", "stop 1", "stop 2", "stop 3"]
    cards = m.controller.cards
    assert [cards[n].spared_at == m.now for n in range(4)] == [True, True, False, False]
    assert cards[2].idle_since == m.now and cards[0].idle_since < m.now - 120


def test_two_supplies_that_fail_together_are_one_time(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.sensor["right"] = {"status": 1}
    unread(m, 3)
    m.sensor.clear()
    assert m.calls == [f"stop {minor}: no permit" for minor in range(4)]
    m.tick(1 + READINGS)
    assert m.mined() == [0, 1, 2, 3]


@pytest.mark.parametrize("later", [1, 2])
def test_another_supply_that_fails_while_the_stop_is_under_way(m, later):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.stuck = {0}  # the miner of card 0 takes its time to end
    m.sensor["left"] = {"status": 1}
    m.tick(later)
    m.sensor["right"] = {"status": 1}
    m.tick(3 - later)  # left cannot be read: nobody has to wait two minutes for that
    assert [call[:6] for call in m.calls] == ["stop 0", "stop 1", "stop 2", "stop 3"]
    assert m.mined() == [0] and m.controller.renew == set()
    m.tick(later)  # nor can right, now
    # The miners that this tick has found gone are not stopped by it any more.
    assert m.controller.renew == {0}
    since = m.controller.cards[0].idle_since
    m.tick(5)  # the same goes on: the two minutes count from when it came on top
    assert m.mined() == [0] and m.controller.cards[0].idle_since == since
    m.stuck = set()
    m.sensor.clear()
    m.tick(READINGS + 4)
    assert m.mined() == [1, 2, 3] and m.status(0)["why"].startswith("unused for")


def test_the_same_supply_that_fails_again_while_the_stop_is_under_way(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0}  # systemd has taken the order, the miner is slow to end
    unread(m, 1)
    assert m.controller.spared == {0, 1} and m.controller.renew == set()
    m.tick(2)  # one good reading
    assert m.controller.spared == {0}
    assert m.controller.supplies[0].misses == 0 and m.controller.renew == set()
    m.sensor["left"] = {"status": 1}
    m.tick(2)
    assert m.controller.renew == set()
    m.tick()  # it begins once more
    assert m.controller.renew == {0}
    since = m.controller.cards[0].idle_since
    assert since == m.now and m.controller.spared == set()
    m.tick(4)
    assert m.controller.cards[0].idle_since == since


def test_a_controller_that_starts_again_spares_nobody(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    m.stuck = {0}
    unread(m, 2)
    assert m.controller.spared == {0} and m.controller.cards[0].spared_at > 0
    m.stuck = set()
    m.restart()
    cards = m.controller.cards
    assert m.controller.spared == set()
    assert {card.spared_at for card in cards.values()} == {float("-inf")}
    m.tick(READINGS + 2)
    assert m.mined() == [] and m.status(0)["why"].startswith("unused for")


def test_a_supply_far_above_its_limit_while_the_stop_is_under_way(m):
    m.supply("left", 1200, 0, 1)
    m.supply("right", 1200, 2, 3)
    warmed_up(m)
    m.stuck = {0, 2}
    unread(m, 2, "right")
    assert m.mined() == [0, 2] and m.controller.renew == set()
    m.base["left"] = 1300  # 1620 W with the miner that has not gone yet
    m.tick(2)
    assert m.controller.renew == {0}  # the one on that supply
    since = m.controller.cards[0].idle_since
    m.tick(3)
    assert m.controller.cards[0].idle_since == since
    m.stuck, m.base["left"] = set(), 100
    m.tick(READINGS + 4)
    assert m.mined() == [1, 2, 3] and m.status(0)["why"].startswith("unused for")


@pytest.mark.parametrize("folders", [0, 2])
def test_a_sensor_that_is_not_one_file(m, folders):
    m.supply("left", 1200, 0, 1)
    sensor = m.settings["supplies"][0]["sensor"]
    m.settings["supplies"][0]["sensor"] = sensor.replace("hwmon*", "no")
    if folders:
        other = m.host.root / "usb/left/left:1.0/dev/hwmon/hwmon9"
        other.mkdir()
        (other / "power1_input").touch()
        m.settings["supplies"][0]["sensor"] = sensor
    m.begin()
    m.tick(203)
    assert m.mined() == [] and f"{folders} files" in supply_of(m)["why"]


def test_a_sensor_that_the_kernel_numbers_anew(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    folder = m.host.root / "usb/left/left:1.0/dev/hwmon"
    (folder / "hwmon4").rename(folder / "hwmon6")
    m.tick(5)
    assert m.calls == [] and supply_of(m)["load"] == 700


def test_no_start_beside_a_miner_whose_draw_nobody_knows(m):
    m.supply("left", 900, 0, 1)
    hold_file = m.host.hold(1, "sticky", "wolf")
    warmed_up(m)
    assert m.mined() == [0]
    m.stuck.add(0)
    del m.gpus[CARD_0]
    hold_file.unlink()
    m.tick(205)
    assert m.mined() == [0] and "does not list card 0" in m.status(1)["why"]
    m.populate(0)
    m.miner(0)["ActiveState"] = "failed"
    m.tick(2)
    assert m.mined() == [1]


def test_a_sensor_read_by_a_real_program(tmp_path):
    (tmp_path / "power1_input").write_text("612000000\n")
    supply = controller.Supply("left", str(tmp_path / "power?_input"), 1200, [])
    reads = SimpleNamespace(popen=subprocess.Popen)
    Controller._read(reads, supply)
    assert supply.reader.wait() == 0
    (tmp_path / "power1_input").unlink()
    Controller._read(reads, supply)
    assert list(supply.loads) == [612] and supply.fresh and supply.misses == 1


def test_a_card_that_no_supply_names(m):
    m.supply("left", 1200, 0, 1)
    warmed_up(m)
    assert m.mined() == [0, 1]
    assert "does not say which power supply" in m.status(2)["why"]
    assert m.status()["used"][uuid(LETTERS[2])] is None


# Controller: heat


def heat(m, minor, **more):
    m.gpus[uuid(LETTERS[minor])] |= more


def test_a_hot_card_loses_its_miner(m):
    m.until_mining()
    heat(m, 1, temp=88)
    m.tick()  # this one starts the sampler
    heat(m, 1, temp=87)
    m.tick(3)
    assert m.calls == []  # one sample is not enough
    heat(m, 1, temp=88)
    m.tick(2)
    assert m.calls == []  # nor two with a cooler one in between
    m.tick()
    assert m.calls == ["stop 1: no permit"] and m.mined() == [0, 2, 3]
    assert m.status()["used"][CARD_1] is None
    m.tick()
    assert "88 C" in m.status(1)["why"]
    assert m.status()["used"][CARD_1] is None
    assert m.controller.cards[1].fails == 0
    [(_, text)] = m.sent
    assert "card 1" in text and "88 C" in text


def test_a_hot_card_has_to_cool_down(m):
    m.until_mining()
    heat(m, 1, temp=90)
    ticks_until(m, lambda: m.calls)
    heat(m, 1, temp=70)
    m.tick(250)
    assert len(m.calls) == 1 and "70 C" in m.status(1)["why"]
    heat(m, 1, temp=69)
    m.tick(2)
    assert m.calls[1:] == ["start 1: mine fake"]


def test_a_hot_card_has_to_cool_down_also_after_a_restart(m):
    m.until_mining()
    heat(m, 1, temp=90)
    ticks_until(m, lambda: m.calls)
    heat(m, 1, temp=75)
    m.restart()
    m.tick(210)
    assert m.mined() == [0, 2, 3] and "75 C" in m.status(1)["why"]
    heat(m, 1, temp=60)
    m.tick(12)
    assert m.mined() == [0, 1, 2, 3]


def test_a_card_that_is_hot_again_when_the_two_minutes_are_over(m):
    m.until_mining()
    heat(m, 1, temp=90)
    ticks_until(m, lambda: m.calls)
    heat(m, 1, temp=60)
    m.tick(20)
    heat(m, 1, temp=75)
    m.tick(30)
    assert len(m.calls) == 1 and "75 C" in m.status(1)["why"]


def test_a_card_that_gets_hot_while_its_miner_is_ending(m):
    m.until_mining()
    m.stuck.add(1)
    m.decide("other")
    m.tick()
    heat(m, 1, temp=91)
    m.tick(4)
    m.stuck.clear()
    m.tick(20)
    assert m.mined() == [0, 2, 3] and "88 C" in m.status(1)["why"]


def test_a_card_whose_miner_has_ended_when_it_turns_out_hot(m):
    m.until_mining()
    heat(m, 1, temp=91)
    m.tick(2)  # the first hot sample
    m.ends(1, "KILL")
    m.decide("other")
    heat(m, 1, temp=60)
    m.tick(20)
    assert 1 not in m.mined() and "88 C" in m.status(1)["why"]
    m.tick(21)
    assert m.permit(1) == "mine other\n"


def test_a_card_that_cools_down_at_once_waits_two_minutes(m):
    m.until_mining()
    heat(m, 1, temp=90)
    ticks_until(m, lambda: m.calls)
    heat(m, 1, temp=40)
    m.tick(40)  # and one tick more: they begin when it has ended
    assert len(m.calls) == 1
    m.tick()
    assert m.calls[1:] == ["start 1: mine fake"]


def test_the_heat_of_somebody_elses_job(m):
    hold_file = m.host.hold(1, "sticky", "wolf")
    m.begin()
    heat(m, 1, temp=91, throttle=0x20)
    m.tick(300)
    hold_file.unlink()
    m.tick(12)
    heat(m, 1, temp=60, throttle=0)
    m.tick(200)
    assert m.mined() == [0, 1, 2, 3]
    m.tick(20)
    assert not [call for call in m.calls if call.startswith("stop")] and not m.sent


@pytest.mark.parametrize("bit", [0x20, 0x40, 0x68])  # seen by software, by hardware
def test_two_minutes_of_throttling_for_heat(m, bit):
    m.until_mining()
    heat(m, 2, throttle=bit)
    m.tick(40)
    assert m.calls == []
    m.tick()
    assert m.calls == ["stop 2: no permit"]
    heat(m, 2, throttle=0)
    m.tick()
    assert "two minutes" in m.status(2)["why"] and len(m.sent) == 1
    m.tick(39)
    assert len(m.calls) == 1
    m.tick()
    assert m.calls[1:] == ["start 2: mine fake"]


def test_two_minutes_are_two_minutes_with_fewer_samples(m):
    m.until_mining()
    heat(m, 2, throttle=0x20)
    before, m.sampler = m.now, {"hangs": True}
    while not m.calls and m.now < before + 300:
        m.tick()  # starts one
        m.tick()  # and finds it still running
        m.samplers[-1].hangs = False
    assert m.calls == ["stop 2: no permit"] and 120 <= m.now - before <= 132


def test_throttling_now_and_then(m):
    m.until_mining()
    for _ in range(100):  # half of the time
        heat(m, 2, throttle=0x20)
        m.tick()
        heat(m, 2, throttle=0)
        m.tick()
    assert m.calls == []
    for _ in range(45):  # two thirds of it: the clocks go up and down
        heat(m, 2, throttle=0x20)
        m.tick(2)
        heat(m, 2, throttle=0)
        m.tick()
    assert m.calls[0] == "stop 2: no permit"


@pytest.mark.parametrize("bit", [0x8, 0x80, 0x88])
def test_throttling_that_is_not_for_heat(m, bit):
    m.until_mining()
    heat(m, 2, throttle=bit)
    m.tick(100)
    assert m.calls == []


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


def test_the_queue_holds_forty(m):
    m.begin()
    for number in range(50):
        m.controller.alert(f"k{number}", "x")
    assert len(json.loads((m.state / "alerts.json").read_text())["queue"]) == 40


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


def standstill(m, hours):
    for _ in range(hours):
        m.jump(3600)
        m.decide()
        m.tick(2)


def test_a_card_that_stands_still_for_a_day_is_told(m):
    """A registration that somebody has forgotten: nothing else would say so."""
    m.until_mining()
    m.host.hold(1, "sticky", "somebody")
    m.host.hold(2, "sticky", "somebody")
    m.ends(1, "KILL")
    m.ends(2, "KILL")
    standstill(m, 23)
    assert m.sent == []
    standstill(m, 2)
    ((_, text),) = m.sent
    assert "card 1 (held by somebody), card 2 (held by somebody)" in text
    assert "card 0" not in text
    standstill(m, 23)
    assert len(m.sent) == 1
    standstill(m, 2)
    assert len(m.sent) == 2


@pytest.mark.parametrize("how", ["somebody computes", "not wanted", "not chosen"])
def test_a_card_that_stands_still_for_a_reason(m, how):
    m.decide(cards=[0])
    m.begin()
    m.host.hold(0, "sticky", "somebody")
    for _ in range(50):
        m.jump(3600)
        if how == "somebody computes":
            m.gpus[CARD_0] = gpu(71)
        cards = [1] if how == "not chosen" else [0]
        m.decide(profile=None if how == "not wanted" else "fake", cards=cards)
        m.tick(3)
        for letter in (LETTERS[minor] for minor in (1, 2, 3)):
            m.controller.still.pop(uuid(letter), None)
    assert m.sent == []


def test_the_time_of_a_standstill_goes_on_after_a_restart(m):
    m.begin()
    m.host.hold(0, "sticky", "somebody")

    def hours(count):
        for _ in range(count):
            m.jump(3600)
            m.decide(cards=[0])
            m.tick(2)

    hours(13)
    m.jump(3 * 86400)  # the host was off: that does not count
    m.decide(cards=[0])
    m.restart()
    hours(10)
    assert m.sent == []
    hours(3)
    assert len(m.sent) == 1


def test_a_miner_that_ends_at_once_for_a_day_is_told(m):
    """Each new start looks like mining for a moment."""
    start = m.start

    def ends(minor):
        start(minor)
        if minor == 0:
            m.ends(0, 1)

    m.start = ends
    m.begin()
    standstill(m, 26)
    (text,) = [text for _, text in m.sent if "nobody else seen" in text]
    assert "card 0 (" in text and "card 1" not in text


def test_a_choice_of_cards_counts_while_nothing_may_be_mined(m):
    m.settings["ready"] = "/none"
    m.begin()
    for _ in range(26):
        m.jump(3600)
        m.decide(cards=[2])
        m.tick(2)
    ((_, text),) = m.sent
    assert "card 2 (the host's own check" in text and "card 0" not in text


def test_the_standstill_of_a_card_that_is_gone_is_forgotten(m):
    m.refuses = "nvml: x"
    m.begin()
    m.controller.still["GPU-of-somebody"] = 1.0
    m.tick(3)
    assert "GPU-of-somebody" in m.controller.still  # maybe not known yet after a boot
    m.refuses = None
    m.jump(60)
    m.tick(3)
    assert "GPU-of-somebody" not in m.controller.still


@pytest.mark.parametrize("nothing", [{"profile": None}, {"cards": []}])
def test_no_standstill_while_nothing_is_to_be_mined(m, nothing):
    """Also of a card that the driver does not name at the moment."""
    m.refuses = "nvml: x"
    m.begin()
    m.controller.still["GPU-of-somebody"] = 1.0
    m.decide(**nothing)
    m.tick()
    assert m.controller.still == {}


def test_a_card_that_the_driver_has_lost_is_told(m):
    m.until_mining()
    del m.gpus[CARD_0]
    standstill(m, 26)
    (text,) = [text for _, text in m.sent if "nobody else seen" in text]
    assert "card 0 (the driver does not list it)" in text and "card 1" not in text


def test_a_driver_that_names_no_card_for_a_day_is_told(m):
    """As if it had failed when the host started."""
    for file in m.p.gpus.glob("*/information"):
        file.write_text(re.sub("GPU-.*", "GPU-????????-????", file.read_text()))
    m.refuses = "nvml: x"
    m.begin()
    standstill(m, 26)
    (text,) = [text for _, text in m.sent if "nobody else seen" in text]
    assert "card 0 (the driver does not say its UUID), card 1" in text


def test_samples_that_fail_for_a_day_are_told(m):
    m.until_mining()
    m.refuses = "nvml: x"
    standstill(m, 26)
    assert any("no GPU sample: nvml: x" in text for _, text in m.sent)


def test_what_a_card_draws_is_in_the_status(m):
    """For the tools that try the miners."""
    m.gpus[CARD_0] = gpu(temp=61, throttle=0x20)
    m.begin()
    m.tick(2)
    seen = m.status(0)
    assert (seen["temp"], seen["throttle"]) == (61, 0x20) and seen["power"] > 0
    m.refuses = "nvml: x"
    m.jump(60)
    m.tick(3)
    assert m.status(0)["power"] is None


def at(m, clock):
    """Sets the clock of the host to the next time it is that late (UTC)."""
    hours, minutes = map(int, clock.split(":"))
    m.jump(((hours * 60 + minutes) * 60 - m.time) % DAY)


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_alerts_wait_until_the_quiet_hours_are_over(m, utc):
    m.settings["quiet"] = ["21:00", "07:00"]
    at(m, "23:14")
    alerts = [{"key": f"k{n}", "text": f"alert {n}"} for n in range(2)]
    m.decide(alerts=alerts)
    m.begin()
    m.tick(3)
    m.decide()  # the causes have gone
    m.restart()
    for clock in ("23:59", "00:00", "06:59"):
        at(m, clock)
        m.decide()
        m.tick(2)
        assert m.sent == []
    at(m, "07:00")
    m.tick(6)
    late = "(this was at 11:14 PM UTC on Friday)"
    assert [text for _, text in m.sent] == [f"alert 0 {late}", f"alert 1 {late}"]


def test_a_cause_that_lasts_is_told_once_a_day(m, utc):
    m.settings["quiet"] = ["21:00", "07:00"]
    m.supply("left", 1200, 0, 1, 2, 3)
    m.sensor["left"] = {"status": 1}
    at(m, "22:00")
    m.begin()
    for _ in range(3 * 48):  # three days, a look every half an hour
        m.jump(1800)
        m.decide()
        m.tick(3)
    sent = [(time.gmtime(m.time - m.now + now), text) for now, text in m.sent]
    sent = [when for when, text in sent if text.startswith("power supply")]
    assert [when.tm_hour for when in sent] == [7, 7, 7]
    assert len({when.tm_mday for when in sent}) == 3


@pytest.mark.parametrize(
    ("quiet", "clock", "waits"),
    [
        (["21:00", "07:00"], "20:59", False),
        (["21:00", "07:00"], "21:00", True),
        (["21:00", "07:00"], "07:00", False),
        (["01:00", "05:30"], "00:59", False),
        (["01:00", "05:30"], "05:29", True),
        (["01:00", "05:30"], "05:30", False),
        (["01:00", "05:30"], "23:00", False),
        (None, "03:00", False),
    ],
)
def test_when_it_is_quiet(m, utc, quiet, clock, waits):
    if quiet:
        m.settings["quiet"] = quiet
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    at(m, clock)
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    m.begin()
    m.tick()
    assert [text for _, text in m.sent] == ([] if waits else ["alert"])


def test_the_time_zone_of_the_owner(m, utc):
    """The clock of the host may show another one."""
    m.settings |= {"quiet": ["21:00", "07:00"], "zone": "Asia/Tokyo"}
    at(m, "13:00")  # 10 PM there
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    m.begin()
    m.tick(3)
    assert m.sent == []
    at(m, "23:00")
    m.tick(3)
    (text,) = [text for _, text in m.sent if text.startswith("alert")]
    assert "this was at 10:00 PM JST on " in text


def test_the_quiet_hours_are_those_of_the_host(m, utc, monkeypatch):
    m.settings["quiet"] = ["21:00", "07:00"]
    at(m, "12:00")
    monkeypatch.setenv("TZ", "XYZ-10")  # 22:00
    time.tzset()
    m.decide(alerts=[{"key": "k", "text": "alert"}])
    m.begin()
    m.tick(3)
    assert m.sent == []


def test_an_alert_that_is_being_sent_when_it_gets_quiet(m, utc):
    m.settings["quiet"] = ["21:00", "07:00"]
    at(m, "20:59")
    m.jump(51)
    m.alert = {"hangs": True}
    m.decide(alerts=[{"key": f"k{n}", "text": f"alert {n}"} for n in range(2)])
    m.begin()
    m.tick(12)
    assert len(m.sent) == 1 and m.alert_children[0].killed


def test_an_alert_queued_by_an_older_version(m):
    queue = [{"key": "k", "text": "alert"}]
    (m.state / "alerts.json").write_text(json.dumps({"queue": queue, "sent": {}}))
    m.begin()
    m.tick()
    assert [text for _, text in m.sent] == ["alert"]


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
    assert {f.name for f in (m.state / "gpu-error").iterdir()} == {uuid(LETTERS[3])}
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
    (
        m.state / "gpu-error" / uuid(LETTERS[3])
    ).unlink()  # wangcoin-status --clear-error 3
    m.tick(40)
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
    assert {f.name for f in (m.state / "gpu-error").iterdir()} == {CARD_0}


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
    assert m.status(3)["doing"] != "out"
    m.jump(60)
    m.tick(2)
    assert m.status(3)["doing"] == "out"


def test_one_failed_read_lets_no_miner_start_on_a_faulty_card(m):
    """The read after it comes before the two unused minutes are over."""
    hold_file = m.host.hold(3, "sticky", "wolf")
    m.begin()
    m.tick(19)
    hold_file.unlink()
    m.tick()  # reads the kernel log, and card 3 is unused from here on
    m.xid(XID)
    m.journal = lambda argv: SimpleNamespace(returncode=1, stdout="", stderr="bad")
    m.tick(20)  # the next read is due, and fails
    del m.journal
    m.tick(30)
    assert m.status(3)["doing"] == "out" and m.mined() == [0, 1, 2]
    assert "start 3: mine fake" not in m.calls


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


def test_a_gpu_error_stays_with_its_card(m):
    """After a restart of the host the driver can number the cards in another order."""
    m.begin()
    m.xid(XID)
    m.jump(60)
    m.tick(2)
    swap(m, 0, 3)
    m.restart()
    m.tick(2)
    assert m.status(0)["doing"] == "out" and m.status(3)["doing"] == "waiting"


def test_a_gpu_error_of_a_card_without_a_uuid_waits_for_it(m):
    """As after a boot, until something has opened the GPUs."""
    file = m.p.gpus / f"{SLOTS[3]}.0/information"
    text = file.read_text()
    file.write_text(re.sub("GPU-.*", "GPU-????????-????", text))
    m.begin()
    m.xid(xid(13))  # what a program causes hides no other
    m.xid(XID)
    m.xid(XID)
    m.xid(f"NVRM: Xid (PCI:{SLOTS[0]}): 79, x")
    m.jump(60)
    m.tick(2)
    assert [f.name for f in (m.state / "gpu-error").iterdir()] == [CARD_0]
    (m.state / "gpu-error" / CARD_0).unlink()  # wangcoin-status --clear-error 0
    m.failing = {"-k", "-q"}  # as if the journal could not be read from now on
    gpus = m.p.gpus.rename(m.p.gpus.with_name("not loaded"))  # by the next controller
    m.restart()
    m.tick(2)
    gpus.rename(m.p.gpus)
    file.write_text(text)
    m.tick(20)
    assert m.status(3)["doing"] == "out"
    assert sum("card 3" in text for _, text in m.sent) == 1
    assert m.status(0)["doing"] == "waiting"  # that one is not read again


@pytest.mark.parametrize("at_once", [False, True])
def test_an_error_right_after_the_driver_was_loaded(m, at_once):
    """The controller was there first, and no sample has succeeded yet."""
    gpus = m.p.gpus.rename(m.p.gpus.with_name("not loaded"))
    m.refuses = "nvml: x"
    m.begin()
    m.xid(XID)
    m.jump(60)
    if at_once:  # the error is read before the driver shows its cards
        m.tick()
    gpus.rename(m.p.gpus)
    m.tick(2)
    m.refuses = None
    m.jump(60)
    m.tick(3)
    assert m.status(3)["doing"] == "out"


def test_a_cleared_error_does_not_come_back_with_a_failed_journal(m):
    m.begin()
    m.xid(XID)
    m.jump(60)
    m.tick()
    m.jump(60)
    m.tick()
    (m.state / "gpu-error" / uuid(LETTERS[3])).unlink()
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
    m.jump(117)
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
    """Card 0: 15 min used at 50%, 15 min reserved at 0%, 2 idle, 28 min mining."""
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
        "uuid": CARD_0,
        "mixed": False,
        "mining_s": 1680,
        "used_s": 900,
        "held_idle_s": 900,
        "idle_s": 120,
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


def test_a_number_that_is_another_card_after_a_restart(m):
    """The time of the card before is not counted for the new one."""
    m.begin()
    m.tick(38)
    m.controller.hour["cards"]["0"]["uuid"] = "GPU-of-somebody"
    m.tick(2)
    line = m.status()["hour"]["cards"]["0"]
    assert line["uuid"] == CARD_0 and line["idle_s"] <= 6 and line["mixed"]
    line = m.status()["hour"]["cards"]["1"]
    assert line["idle_s"] > 100 and not line["mixed"]
    m.jump(3600)
    m.tick(2)
    assert [line["mixed"] for line in m.hours()[:4]] == [True, False, False, False]


def test_a_restart_after_the_hour(m):
    m.time = HOUR_START
    m.begin()
    m.tick(30)
    m.jump(3600)
    m.begin()
    m.tick()
    assert len(m.hours()) == 4
    assert sum(m.hours()[0][key] for key in ("used_s", "idle_s")) == 90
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
    m.tick(10, seconds=10)
    assert m.calls == []
    assert "WANGCOIN_TEST_IDLE_S" in capsys.readouterr().err


def test_live_mode_only_with_its_file(m, monkeypatch, capsys):
    monkeypatch.setenv("WANGCOIN_TEST_IDLE_S", "20")
    m.decide(tests={"0": {"id": 1, "args": "cat /home"}, "1": "damaged"})
    m.begin()
    m.tick(10, seconds=10)
    assert "unused" in m.status(0)["why"]
    assert m.calls == [] and "test" not in m.status(0)
    assert capsys.readouterr().err.count("WANGCOIN_TEST_IDLE_S") == 1


def test_live_a_test_runs_once(m, monkeypatch):
    live(m, monkeypatch, idle=None)
    test = {"id": 7, "args": "cat  /home"}
    m.decide(None, tests={"0": test})
    m.begin()
    m.tick()
    assert m.calls == ["start 0: test cat /home"]  # without the two minutes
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


def reboot(m, number, hours=1):
    m.jump(hours * 3600)
    boot = f"{number:08x}{BOOT[8:]}"
    m.p = dataclasses.replace(m.p, boot_id=boot)
    m.decide()
    m.restart()
    m.tick(2)


def test_a_host_that_restarts_again_and_again_is_not_mined_on(m):
    """Maybe mining is what brings it down."""
    m.begin()
    for number in range(1, 3):
        reboot(m, number)
        assert m.sent == [] and m.status(0)["doing"] == "waiting"
    reboot(m, 3)
    assert len(m.sent) == 1 and "restarted 3 times in a day" in m.sent[0][1]
    assert m.status(0)["doing"] == "off" and "wangcoin-start" in m.status(0)["why"]
    reboot(m, 4, hours=30)  # that alone does not switch it on again
    assert m.status(0)["doing"] == "off"
    os.utime(m.p.state / "enabled", ns=(5, 5))  # wangcoin-start
    m.tick()
    assert m.status(0)["doing"] == "waiting"
    reboot(m, 5)
    assert m.status(0)["doing"] == "waiting" and len(m.sent) == 1


def test_restarts_of_the_host_after_a_quiet_week(m):
    m.begin()
    m.jump(7 * 86400)
    for number in range(1, 4):
        reboot(m, number)
    assert any("restarted 3 times in a day" in text for _, text in m.sent)
    assert m.status(0)["doing"] == "off"


def test_restarts_of_the_host_on_different_days(m):
    m.begin()
    for number in range(1, 8):
        reboot(m, number, hours=13)
    assert m.sent == [] and m.status(0)["doing"] == "waiting"


def test_a_live_test_runs_after_many_restarts_of_the_host(m):
    m.begin()
    for number in range(1, 4):
        reboot(m, number)
    (m.p.state / "live-test").touch()
    m.decide()
    m.tick()
    assert m.status(0)["doing"] == "waiting"


def test_nothing_is_mined_before_the_host_has_checked_itself(m):
    ready = m.host.root / "ready"
    m.settings["ready"] = str(ready)
    m.begin()
    m.tick()
    m.jump(700)
    m.tick(2)
    assert m.status(0)["doing"] == "off" and "own check" in m.status(0)["why"]
    ready.write_text(f"{EARLIER_BOOT}\nchecked\n")  # before the last restart
    m.tick()
    assert m.status(0)["doing"] == "off"
    ready.unlink()
    os.mkfifo(ready)  # nobody writes to it: reading would wait for ever
    m.tick()
    assert m.status(0)["doing"] == "off"
    ready.unlink()
    elsewhere = m.host.root / "elsewhere"
    elsewhere.write_text(f"{BOOT}\n")
    ready.symlink_to(elsewhere)
    m.tick()
    assert m.status(0)["doing"] == "off"
    ready.unlink()
    ready.write_text(f"{BOOT}\nchecked\n")
    m.tick(6)
    assert m.status(0)["doing"] == "mining", m.status(0)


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


def test_when_it_begins_that_a_supply_cannot_be_read():
    supply = Supply("left", "", 1200, [])
    begun = []
    for good in (1, 0, 0, 0, 1, 0, 1, 0, 0, 1, 1, 0, 0):
        supply.take(0, b"500000000") if good else supply.miss("no")
        begun.append(supply.begins())
    assert begun == [0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1]
