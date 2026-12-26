#!/usr/bin/python3 -I
"""Decides every 3 seconds which cards may mine, and starts and stops their miners.

A miner runs only on a card that nothing else has used for two minutes, and only with
the permit written here just before its start. systemd binds every miner to this
service: when it ends or hangs, the miners end. So a tick that fails is not caught.
"""

import contextlib
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wangcoin.cards import (
    Hold,
    Paths,
    clean,
    counts,
    dpkg_busy,
    driver_version,
    gpu_minors,
    gpu_slots,
    holds,
    live_claims,
    lock_is_free,
    miner_unit,
    populated,
)

TICK_S = 3
IDLE_S = 120
HOUR, DAY = 3600, 86400
COMMAND_S = 3  # for each command, and none is started
BUDGET_S = 10  # once a tick has taken this long
SAMPLER = Path(__file__).with_name("sampler.py")
SAMPLER_S = 5
ALERT_S, ALERT_RETRY_S = 20, 600
LATE_S = 60  # from then on an alert says when it was raised
LEFT_S = 600  # that a live test may be without a decision
WOLF_S = 60  # that running miners go on after Wolf's claim, until it names its cards
NET_S = 15  # that a network may be up without a miner, until its end is asked for
NET_ALERT_S = 300  # until an alert says that it does not end
SLICE = "/wangcoin.slice"
TEST_IDLE = "WANGCOIN_TEST_IDLE_S"
# Taken out of the environment: systemctl would report to it as well, and systemd
# logs every message that is not from this process.
NOTIFY_SOCKET = os.environ.pop("NOTIFY_SOCKET", None)
PARTS = ("mining_s", "used_s", "held_idle_s", "idle_s")  # of an hour of a card
TIMES = ("throttle_s", "starved_s")
TEST_PROFILE = "fake"  # earns nothing: the market job must not expect a payout for it

NOT_STARTED = 256  # no exit status: the service never ran
KEPT_OUT = 257  # nor did this one, because a service of the host was not up
# LogNamespace= makes the miners need these two.
JOURNAL = [f"systemd-journald{kind}@{'wangcoin'}.socket" for kind in ("", "-varlink")]
# A drop-in of the host can bind the miners to a service of the host. systemd shows in
# these properties what a unit requires. A name from there becomes an argument of
# systemctl: so only a service that is not one of ours, in the characters of a unit
# name, and not beginning like an option.
REQUIRES = ("Requires", "Requisite", "BindsTo")
HOST_SERVICE = re.compile(r"(?!-|wangcoin)[A-Za-z0-9:_.\\@-]+\.service")
EVICTED = -9  # miners are stopped with SIGKILL; `launch` gives the other three
REFUSED = {EVICTED, 75, 76, 77}
BROKEN = {
    NOT_STARTED: "its service does not start",
    12: "its memory test cannot run",
    78: "the loaded NVIDIA driver is not the installed one",
    79: "launch finds no passed memory test for the loaded driver",
    80: "its profile is not installed",
    81: "its memory cannot be wiped",
    226: "systemd cannot set up its sandbox",
}
# A GPU error in the kernel log: NVRM: Xid (PCI:0000:01:00): 79, ...
XID = re.compile(
    r"NVRM: Xid \((?:PCI:)?([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2})\S*: (\d+)"
)
# What a program causes by itself. From NVIDIA's list for Ampere and newer GPUs, read on
# 2026-12-22: docs.nvidia.com/deploy/xid-errors/latest/analyzing-xid-catalog.html
# In: the codes that it puts down to the application first, in its text or by the advice
# CHECK_APP/CUDA. Out, although a program can be behind them: 8 and 109 (cause open), 32
# ("quality issues on PCI"), 37 ("Driver firmware error") and 80 (wrong checksum of
# commands). Those and all others, unknown ones too, take the card out.
XID_OF_PROGRAMS = {
    11,  # invalid commands
    13,  # "general user application faults"
    14,  # "Fake or injected error from userspace"
    25,  # illegal commands
    31,  # memory page fault: "application-level bugs"
    43,  # "a user application error"; "The GPU remains in a healthy state"
    45,  # the program was killed, as our own miners are
    69,  # wrong use of the graphics engine
    137,  # as 31, over NVLink
    174,  # the program was killed (not yet in use)
}

# Power supplies. One high reading is enough to stop a miner, and also to keep one from
# starting for the next twelve seconds. The average of those seconds would not do for a
# start: a load that goes up and down would then start a miner and stop it again.
READINGS = 4  # that a start goes by, one in every tick
FAR = 1.15  # times the limit: all miners on that supply stop at once
SETTLE_S = 8  # after a stop, until the next one: the readings are 3 to 6 s behind
# A sensor can stop answering while its supply works on, and the host may put it right
# within a minute or two. The miners stop as for any supply that cannot be read. But a
# card whose miner stops for nothing else keeps its unused time, once in CALM_S, counted
# from the last such stop that systemd took.
CALM_S = 600
# A card also draws through its slot, which another supply can feed: at most so many watts.
SLOT_W = 75
# Heat, in degrees Celsius. nvidia-smi says of the RTX 3090: the card tries to stay at 83,
# and lowers its clocks from 93 by software and from 95 by hardware. So at 88 its cooler
# is no longer enough, and there is some room left. Unused cards were seen at 41 to 52: one
# that is still at 70 has not cooled down.
HOT, COOLED = 88, 70
# Reasons for lower clocks that mean heat, as nvml.h describes them: 0x20, by software,
# for a GPU or a memory that is too hot; 0x40, by hardware, for "temperature being too
# high". The RTX 3090 shows neither the temperature nor the limit of its memory, so
# nobody can tell whether 0x20 works for its memory, too. 0x8 can also mean power.
HEAT = 0x20 | 0x40
# Time without lower clocks counts backwards: near the limit they go down and up again.
HEAT_S = 120


@dataclass
class Card:
    minor: int
    uuid: str
    idle_since: float | None = None
    running: bool = False  # a start was asked for, and its end has not been seen
    asked_stop: bool = False
    started_at: float = 0.0
    fails: int = 0  # in a row
    blocked_until: float = 0.0
    halted: str = ""  # why its miner was stopped for power or heat, for status
    kept_out: int = 0  # starts in a row that a service of the host kept from running
    spared_at: float = float("-inf")  # the tick whose stop systemd took and spared it
    # From the samples since its miner was started.
    hot: int = 0  # in a row
    slowed_s: float = 0.0  # time with lower clocks for heat, less that without
    draws: deque = field(default_factory=lambda: deque(maxlen=READINGS))  # in watts


@dataclass(frozen=True)
class Seen:
    used: str | None  # the reason, for status
    populated: bool | None
    net_active: bool | None
    exit_code: int | None  # of a miner that has ended since the last tick


def step(
    card: Card, seen: Seen, now: float, may_start: bool, idle_s: float = IDLE_S
) -> str | None:
    """What to do with a card's miner: "start", "stop" or nothing."""
    if seen.used:
        card.idle_since, card.halted = None, ""
    elif card.idle_since is None:
        card.idle_since = now
    if card.running and seen.exit_code is not None:
        _ended(card, seen, now)
    if card.running and seen.populated:
        card.kept_out = 0
        if now - card.started_at >= HOUR:
            card.fails = 0
    may_run = may_start and not seen.used
    if card.running or seen.populated:
        if may_run and card.running and not card.asked_stop:
            return None
        card.asked_stop = True
        return "stop"
    if not may_run or seen.populated is None or seen.net_active is not False:
        return None
    if now < card.blocked_until or now - card.idle_since < idle_s:
        return None
    card.running, card.asked_stop, card.started_at = True, False, now
    card.halted, card.hot, card.slowed_s = "", 0, 0
    card.draws.clear()
    return "start"


def _ended(card: Card, seen: Seen, now: float) -> None:
    if seen.exit_code != KEPT_OUT:
        card.kept_out = 0
    if not card.asked_stop and not seen.used:
        card.idle_since = now
        fast = now - card.started_at < 60 and seen.exit_code not in REFUSED
        if seen.exit_code == KEPT_OUT:  # no failure of the miner: so no longer wait
            card.kept_out += 1
        elif fast or seen.exit_code in BROKEN:
            card.fails += 1
            if card.fails >= 3:
                card.blocked_until = now + min(1800 * 2 ** (card.fails - 3), 14400)
    card.running = card.asked_stop = False


@dataclass
class Supply:
    """A power supply, as in host.json."""

    name: str
    sensor: str  # a pattern that fits one file: the load in microwatts
    watts: float
    cards: list[str]  # UUIDs
    reader: subprocess.Popen | None = None  # reads the sensor
    killed: bool = False
    loads: deque = field(default_factory=lambda: deque(maxlen=READINGS))  # in watts
    fresh: bool = False  # the last one has come in this tick
    misses: int = 0  # in a row
    why: str = ""  # of the last one
    stopped_at: float = float("-inf")
    unread: bool = False  # two misses in a row or more, as the last tick left it

    def __str__(self) -> str:
        return f"power supply {self.name}"

    def begins(self) -> bool:
        """Once in a tick, after the reading: whether it has just begun that the supply
        cannot be read. One good reading in between, and it begins anew."""
        begins, self.unread = self.misses >= 2 and not self.unread, self.misses >= 2
        return begins

    def take(self, code: int, output: bytes) -> None:
        """A reading: exit status and output of `cat`."""
        try:
            load = int(output) / 1e6
        except ValueError:
            load = 0
        if code or load <= 0:
            return self.miss("its sensor gives no number of watts")
        self.loads.append(load)
        self.fresh, self.misses = True, 0

    def miss(self, why: str) -> None:
        self.misses += 1
        self.why = why
        if self.misses >= 2:
            self.loads.clear()


@dataclass
class Facts:
    lock_free: dict[int, bool]  # only of cards without a miner
    holds: dict[str, list[Hold]]  # those that count
    claims: list[str]
    paused: bool
    dpkg: bool
    sample: dict | None  # the last good one
    bad_samples: int  # in a row, since then
    sample_why: str
    miner_pids: dict[int, set[int]]  # at the time of the sample
    wolf_waits_s: float | None = None  # that Wolf has had a claim but no registration


def wolf_registered(p: Paths, held: dict[str, list[Hold]]) -> bool:
    """Whether Wolf has named its cards. Its claim alone does not say which."""
    return any(
        hold.kind == "sticky" and hold.target == "wolf" and counts(p, hold)
        for of_card in held.values()
        for hold in of_card
    )


def used_reason(minor: int, uuid: str, facts: Facts) -> str | None:
    """Why a card counts as used, or None."""
    held = facts.holds[str(minor)]
    names = {
        "cgroup": "job in {0.label}",
        "sticky": "held by {0.target}",
        "unreadable": "a registration that cannot be read",
    }
    holders = ", ".join(names[hold.kind].format(hold) for hold in held)
    if facts.lock_free.get(minor) is False:
        return holders or "a job holds its lock"
    if facts.sample is None:
        return "not sampled yet"
    if uuid not in facts.sample["gpus"]:
        return "the driver does not list it"
    pids = set(facts.sample["gpus"][uuid]["pids"])
    if others := pids - facts.miner_pids.get(minor, set()):
        return f"process {min(others)} uses it"
    if holders:
        return holders
    if others := [name for name in facts.claims if name != "wolf"]:
        return f"GPU claim {others[0]}"
    if facts.wolf_waits_s is not None and facts.wolf_waits_s >= WOLF_S:
        return "GPU claim wolf, without a registration that names its cards"
    if facts.paused:
        return "GPU work is announced (whisper-job's pause file)"
    if facts.dpkg:
        return "packages are being installed"
    if facts.holds["maintenance"]:
        return "maintenance"
    if facts.bad_samples and facts.sample_why == "maintenance":
        return "maintenance holds the sampler"
    if facts.bad_samples >= 2:
        return f"no GPU sample: {facts.sample_why}"
    return None


def only_sampled(facts: Facts) -> Facts:
    """What `wangcoin-status --free` cannot see by itself while this controller runs."""
    return replace(
        facts,
        lock_free=dict.fromkeys(facts.lock_free, True),
        holds=dict.fromkeys(facts.holds, []),
        claims=[],
        paused=False,
        dpkg=False,
        wolf_waits_s=None,
    )


@dataclass(frozen=True)
class Decision:
    """The market job's decision. Without a valid one nothing is mined."""

    profile: str | None
    why: str
    valid: bool = True
    cards: frozenset | None = None  # None: all
    restart: dict[int, int] = field(default_factory=dict)
    tests: dict[int, tuple[int, str]] = field(default_factory=dict)
    alerts: list[tuple[str, str]] = field(default_factory=list)


def read_decision(file: Path, now: float, live: bool) -> Decision:
    try:
        given = json.loads(file.read_text())
        profile, cards = given["profile"], given["cards"]
        if not now < given["until"] <= now + 4 * HOUR:
            return Decision(None, "the market job's decision is out of date", False)
        if profile is not None and not re.fullmatch(r"[a-z0-9-]+", profile):
            raise ValueError
        if type(cards) not in (list, type(None)):
            raise ValueError
        if any(type(minor) is not int for minor in cards or ()):
            raise ValueError
        return Decision(
            profile,
            str(given.get("why", "")),
            cards=None if cards is None else frozenset(cards),
            restart={int(n): int(i) for n, i in given.get("restart", {}).items()},
            tests={
                int(n): (int(test["id"]), " ".join(test["args"].split()))
                for n, test in (given.get("tests", {}) if live else {}).items()
            },
            alerts=[(str(a["key"]), str(a["text"])) for a in given.get("alerts", [])],
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        why = f"no readable decision of the market job ({type(error).__name__})"
        return Decision(None, why, False)


@dataclass(frozen=True)
class Run:
    """What a card's service was last started for."""

    permit: str
    test: int | None  # the id, if live.py asked for it
    driver: str
    before: str  # the unit's invocation id before the start
    seen: bool = False  # its miner, in the unit's cgroup, in a tick since the start


def log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def notify(text: str, wait: bool = False) -> None:
    """Tells systemd something, as sd_notify does. In a tick it does not wait: if
    systemd does not read, the message is lost, and the next tick sends another."""
    if NOTIFY_SOCKET:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as service:
            service.setblocking(wait)
            with contextlib.suppress(BlockingIOError):
                service.sendto(text.encode(), re.sub("^@", "\0", NOTIFY_SOCKET))


def run(argv, timeout: float, **options) -> subprocess.CompletedProcess:
    """subprocess.run, without its wait for a killed command that does not end."""
    child = subprocess.Popen(argv, **options)
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        raise
    return subprocess.CompletedProcess(argv, child.returncode, out, err)


def lives_elsewhere(pid: int, cgroup: str) -> bool:
    """Whether a process exists, and not in this cgroup. A zombie still has its cgroup,
    although cgroup.procs does not list it."""
    try:
        return Path(f"/proc/{pid}/cgroup").read_text() != f"0::{cgroup}\n"
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        return True


def may_exist(file) -> bool:
    """Whether there is something, or nobody can tell."""
    try:
        os.lstat(file)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


def _text(file: Path) -> str:
    try:
        return file.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def _load(file: Path) -> dict:
    """A JSON file of our own, or {} if it is missing or damaged."""
    try:
        content = json.loads(_text(file))
    except ValueError:
        return {}
    return content if isinstance(content, dict) else {}


def _write(file: Path, text: str) -> None:
    temporary = file.with_name(f".{file.name}")
    temporary.write_text(text)
    temporary.chmod(0o644)  # the miners' users read some of these
    temporary.replace(file)


def _settled(unit: dict) -> bool:
    return unit["ActiveState"] in ("inactive", "failed") and not unit["Job"]


class Controller:
    def __init__(self, paths, host, run, popen, clock, wall):
        """`run`: as below; `popen`: subprocess.Popen; `clock`: monotonic; `wall`: epoch"""
        self.p, self.host, self.run, self.popen = paths, host, run, popen
        self.clock, self.wall = clock, wall
        self.state = paths.state / "state"
        self.permits = paths.run / "permit"
        self.said: dict[str, str] = {}
        self.cards: dict[int, Card] = {}
        self.slots: dict[str, int] = {}
        self._find_cards()
        self.runs: dict[int, Run] = {}
        self.queued: dict[int, bool] = {}  # whether systemd took the last start
        # Card -> the services of the host that its miner's unit requires.
        self.required: dict[int, set[str]] = {}
        self.down: dict[int, dict[str, str]] = {}  # of those: what kept a start out
        self.wipe: dict[int, str] = {}  # the driver with which data was left behind
        self.restarts: dict[int, int] = {}
        self.used: dict[str, str | None] = {}  # UUID -> why, from only_sampled()
        self.foreign: set[int] = set()  # their miner, not ours, has yet to be stopped
        self.decided_at = clock()
        self.left_behind: tuple[float | None, float] = (
            None,
            0.0,
        )  # see _watch_live_test()
        self.stops_fail_since: float | None = None
        # Card -> since when its network is up without a miner, and when its end was
        # last asked for (at first the same time).
        self.alone: dict[int, list[float]] = {}
        self.alone_told: set[int] = set()  # those whose alert has been raised
        self.wolf_waits_since: float | None = None

        self.sampler = None
        self.sampler_killed = False
        self.sampled_at = float("-inf")
        self.window: dict[int, set[int]] = {}  # miners' pids while the sampler runs
        self.sample, self.bad_samples, self.sample_why = None, 0, ""
        self.good_at = float("-inf")  # when the last good one came in
        self.supplies = [Supply(**given) for given in host["supplies"]]
        self.mined_at = float("-inf")  # when a miner was last seen
        self.spared: set[int] = set()  # stops under way that left the unused time alone
        self.miner_pids: dict[int, set[int]] = {}

        # What a controller before this one left behind.
        old = _load(self.state / "status.json")
        self.tests = {
            int(minor): card["test"]
            for minor, card in old.get("cards", {}).items()
            if "test" in card
        }
        # Where the kernel log was last read to: a cursor, and the time in case that
        # does not work. The first controller begins at the end of the log.
        self.journal = old.get("journal") or {"cursor": None, "time": None}
        self.log_read_at = float("-inf")
        self.hour = old.get("hour") or {}
        written = _text(self.state / "hours.jsonl").splitlines()[-1:]
        if not self.hour or f'"hour": {self.hour["hour"]},' in "".join(written):
            self.hour = {"hour": self._this_hour(), "cards": {}}
        # UUID -> since when that card could have earned and has not. Time without a controller
        # does not count.
        gap = max(0, wall() - old.get("time", wall()))
        self.still = {uuid: at + gap for uuid, at in old.get("still", {}).items()}
        self.cooling = set(old.get("cooling", []))  # UUIDs: stopped for heat
        self.zone = ZoneInfo(host["zone"]) if "zone" in host else None
        self.uses: dict[int, tuple] = {}  # what each card did since the last tick
        self.last_tick = clock()

        alerts = _load(self.state / "alerts.json")
        blank = {"time": wall()}  # an older version kept none
        self.queue: list[dict] = [blank | entry for entry in alerts.get("queue", [])]
        self.sent: dict[str, float] = alerts.get("sent", {})
        self.retry_at: dict[str, float] = {}
        self.sending = None  # key, process, start
        self._note_start()

    def tick(self) -> None:
        now = self.started = self.clock()
        self._account(now)
        self._send_alerts(now)
        self._check_numbers()  # before the next line reads them anew
        self._poll_sampler(now)
        if self.journal.get("nameless"):  # maybe the driver has just said a UUID
            self._mark_errors([])
        for supply in self.supplies:
            self._read(supply)
        live = (self.p.state / "live-test").exists()
        idle_s = self._idle_time(live)
        decision = chosen = self._decision(now, live)
        if not live and (bar := self._bar()):
            decision = replace(decision, profile=None, why=bar)
        self._watch_live_test(now, live and not decision.valid)
        self.foreign |= self._foreign_permits()
        restart = self.foreign | self._restarts(decision)

        units = self._show()
        driver = driver_version(self.p)
        inside = {n: populated(self.p, f"{SLICE}/{miner_unit(n)}") for n in self.cards}
        ended = {n: self._exit_code(n, units, inside[n]) for n in self.cards}
        facts = self._facts(inside)
        sampled = only_sampled(facts)
        halts, hot = self._guard_power(now, ended), self._guard_heat()
        halts, renew = halts | hot, self.renew | hot.keys()
        spare = self.spare - renew
        stops, starts, found, alone = set(self.foreign), {}, {}, set()
        sparing = set()  # stops that leave the two minutes alone, if systemd takes them
        for minor, card in self.cards.items():
            code, unit = ended[minor], units.get(miner_unit(minor))
            if code is not None:
                log(f"card {minor}: `{self.runs[minor].permit}` ended with {code}")
                self.said.pop(f"card {minor}", None)
                self._finish(card, code)
            out = self._out(card, driver)
            used = used_reason(minor, card.uuid, facts)
            seen_used = used_reason(minor, card.uuid, sampled)
            if not driver:
                used = seen_used = "no NVIDIA driver is loaded"
            if inside[minor] is None:
                used = seen_used = "whether a miner runs there cannot be read"
            want, test = self._want(card, decision, driver)
            halt = halts.get(minor)
            hold = None if out or used else self._hold(card)
            going = card.running and code is None  # no end of its run was seen
            same = going and want == self.runs[minor].permit and minor not in restart
            # Wolf has a claim, but has not said which cards: nothing starts then, nor
            # may a start go on that systemd has only queued.
            wolf = facts.wolf_waits_s is not None and not inside[minor]
            # Whether nothing but a halt ends a run that is plainly there: its miner in
            # the cgroup, its unit active with nothing queued. (Somebody who uses the
            # card ends it, too: that is for step() to see.)
            alive = same and inside[minor] is True and unit is not None
            if alive:  # and systemd says both in as many words
                alive = unit.get("ActiveState") == "active" and unit.get("Job") == ""
            if going:
                may_start = same and not halt
            else:
                may_start = (
                    want is not None
                    and not hold
                    and minor not in self.foreign
                    and unit is not None
                    and _settled(unit)
                )
            if wolf:
                may_start = False
            net_active = self._net_active(minor, units)
            seen = Seen(out or used, inside[minor], net_active, code)
            if halt:
                card.halted = halt
            # The two unused minutes begin again, unless the supply is the only reason
            # that such a run ends: also for a spared stop that is still under way when
            # another reason comes.
            another = (minor in spare and not alive) or (
                minor in self.spared and not same
            )
            if minor in renew or another:
                card.idle_since = now
                self.spared.discard(minor)
            fails, kept_out = card.fails, card.kept_out
            order = step(card, seen, now, may_start, idle_s if test is None else 0)
            if card.idle_since is None:  # somebody uses it
                self.spared.discard(minor)
            elif minor in spare and alive and order == "stop":
                sparing.add(minor)
            if order == "start":
                self.cooling.discard(card.uuid)
                starts[minor] = Run(want, test, driver, unit["InvocationID"])
                log(f"card {minor}: start `{want}`")
            elif order == "stop":
                stops.add(minor)
                why = seen.used or halt or (f"for `{want}`" if want else decision.why)
                self._say(f"card {minor}", f"card {minor}: stop: {why}")
            if 3 <= card.fails != fails and code in BROKEN:
                text = f"card {minor} does not mine: {card.fails} failures in a row, "
                self.alert(f"broken-{card.uuid}", f"{text}the last one: {BROKEN[code]}")
            if 3 <= card.kept_out != kept_out:
                text = f"no miner starts on card {minor}, maybe on others: "
                text += f"{self._why_down(minor)}. The next tries come by themselves."
                self.alert(f"kept-out-{','.join(self.down[minor])}", text)
            # After step(): a start that it has just ordered counts as a miner there.
            if self._net_alone(card, unit, inside[minor], units):
                alone.add(minor)
            self.used[card.uuid] = seen_used
            found[minor] = (card, seen, bool(out), used, want, hold)
        self._remove_permits()
        self._stop(stops, now)
        if self.stops_fail_since is None:
            for minor in sparing:
                self.cards[minor].spared_at = now
            self.spared |= sparing
        else:  # systemd has not taken the stops: no card is spared by one of them
            for minor in (self.spared | sparing) & stops:
                self.cards[minor].idle_since = now
            self.spared -= stops
        self._start(starts)
        self._read_kernel_log(now)
        self._end_networks(alone, now)  # last: it may use up the time for commands
        self._write_status(found, decision, chosen, idle_s, live)
        notify("WATCHDOG=1")

    # Cards, permits and units

    def _find_cards(self) -> None:
        """Adds the GPUs that have a lock file. `unknown` holds the rest of the files:
        after a boot the driver knows no UUID until something has opened the GPUs."""
        names = os.listdir(self.p.state / "cards")
        files = {int(name) for name in names if name.isdecimal()}
        for uuid, minor in gpu_minors(self.p).items():
            if minor in files and minor not in self.cards:
                self.cards[minor] = Card(minor, uuid)
        self.cards = dict(sorted(self.cards.items()))
        self.slots |= self._read_slots()
        self.unknown = files - self.cards.keys()

    def _foreign_permits(self) -> set[int]:
        """Removes every permit that is not as written here. Returns the cards whose
        miner has to stop."""
        ours = {
            str(minor): self.runs[minor].permit + "\n"
            for minor, card in self.cards.items()
            if card.running and not card.asked_stop
        }
        found = {name: _text(self.permits / name) for name in os.listdir(self.permits)}
        wrong = {n for n in ours | found if ours.get(n) != found.get(n)}
        for name in wrong:
            log(f"permit {name} is not as written here")
            (self.permits / name).unlink(missing_ok=True)
        return {int(name) for name in wrong if re.fullmatch(r"[0-9]+", name)}

    def _remove_permits(self) -> None:
        for minor, card in self.cards.items():
            if not card.running or card.asked_stop:
                (self.permits / str(minor)).unlink(missing_ok=True)

    def _command(self, *argv: str):
        """Runs a command for at most 3 s. None: it failed or did not finish. False:
        this tick has no time left for it."""
        if self.clock() - self.started >= BUDGET_S:
            self._say("budget", f"no time left for {argv[0]} {argv[1]}")
            return False
        try:
            done = self.run(
                argv,
                timeout=COMMAND_S,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            self._say(argv[1], f"{argv[0]} {argv[1]}: {type(error).__name__}")
            return None
        if done.returncode and argv[0] == "systemctl":
            self._say(argv[1], f"systemctl {argv[1]}: {done.stderr.strip()}")
            return None
        self.said.pop(argv[1], None)
        return done

    def _systemctl(self, verb: str, minors):
        options = ("--no-block", "--no-ask-password")
        return self._command("systemctl", verb, *options, *map(miner_unit, minors))

    def _show(self) -> dict[str, dict]:
        """The state of every miner and what it needs, by name; {} if it failed. The
        services of the host that systemd then names as required are asked about, too,
        from the next tick on."""
        names = []
        for n in self.cards:
            names += [miner_unit(n), self._net_unit(n), f"wangcoin-fwd-*@{n}.socket"]
        if not names:
            return {}
        names += JOURNAL
        names += sorted(set().union(*self.required.values()))  # from the tick before
        keys = "Id,ActiveState,Job,InvocationID,ExecMainCode,ExecMainStatus,Result"
        keys = ",".join([keys, *REQUIRES])
        done = self._command("systemctl", "show", "-p", keys, *names)
        units = {}
        for block in done.stdout.strip().split("\n\n") if done else []:
            unit = dict(line.partition("=")[::2] for line in block.splitlines())
            units[unit["Id"]] = unit
        if done:  # a show that failed keeps what was learned
            self.required = {}
        for n in self.cards:
            if unit := units.get(miner_unit(n)):
                words = " ".join(unit.get(key, "") for key in REQUIRES).split()
                # A name with a backslash is shown in quotes, its backslashes doubled.
                words = [word.strip('"').replace("\\\\", "\\") for word in words]
                self.required[n] = {w for w in words if HOST_SERVICE.fullmatch(w)}
        return units

    @staticmethod
    def _net_unit(minor: int) -> str:
        return f"wangcoin-net@{minor}.service"

    def _net_active(self, minor: int, units: dict) -> bool | None:
        unit = units.get(self._net_unit(minor))
        # `failed` is as good as inactive: its namespace is gone.
        return unit and unit["ActiveState"] not in ("inactive", "failed")

    def _exit_code(self, minor: int, units: dict, inside: bool | None) -> int | None:
        """How the miner started last has ended; None if it has not, or who knows."""
        unit = units.get(miner_unit(minor))
        if self.cards[minor].running:
            run = self.runs[minor]
            # In a new invocation the unit is active, or its main process has ended.
            new = unit and unit["InvocationID"] not in ("", run.before)
            shown = new and (
                unit["ActiveState"] == "active" or int(unit["ExecMainCode"])
            )
            if inside or shown:
                # Kept here: systemd forgets a unit that ended with 0.
                self.runs[minor] = replace(run, seen=True)
        if not self.cards[minor].running or inside is not False:
            return None
        if unit is None or not _settled(unit):
            return None
        code = int(unit["ExecMainCode"])  # as in waitid(): 1 exited, 2 and 3 killed
        status = int(unit["ExecMainStatus"])
        invocation, before = unit["InvocationID"], self.runs[minor].before
        new = invocation not in ("", before)
        ran = code and new
        # A service of the host that does not come up is `activating` between systemd's
        # tries, and `failed` only after the last one: all but `active` counts. It has
        # kept out only a start whose miner was never seen: one that was seen has run.
        # (A miner that ended with 0 within a tick, before it was seen, while that
        # service went down, cannot be told from a start that never ran.)
        blank = {"ActiveState": "not shown"}
        down = {
            name: state
            for name in sorted(self.required.get(minor, ()))
            if (state := units.get(name, blank)["ActiveState"]) != "active"
        }
        kept_out = down and not ran and not self.runs[minor].seen
        if not kept_out:  # then what keeps a later start from running is said again
            self.said.pop(f"required {minor}", None)
        # The sandbox shows the permit: without it systemd cannot set it up, and says 226.
        if not ran or (code, status) == (1, 226):
            if not (self.permits / str(minor)).exists():
                return 77
        if ran:
            if code == 1:
                return status
            return 128 + status if unit["Result"] == "oom-kill" else -status
        # systemd forgets a unit that ended with 0, and one that never ran. If that is
        # because something it needs failed, that is still there as `failed`. Not by the
        # end of a name alone: the name of a service of the host may end like these.
        needs = (self._net_unit(minor), *JOURNAL)
        failed = any(
            unit["ActiveState"] == "failed"
            for name, unit in units.items()
            if name in needs
            or (name.startswith("wangcoin-fwd-") and name.endswith(f"@{minor}.socket"))
        )
        if kept_out:
            self.down[minor] = down
            text = f"card {minor}: its start never ran: {self._why_down(minor)}"
            self._say(f"required {minor}", text)
            # Only when that is certain, and nothing else was in the way as well, is
            # the card spared the longer waits after failures.
            shown = all(name in units for name in down)
            sure = shown and self.queued[minor] and not failed and not new
            return KEPT_OUT if sure else NOT_STARTED
        # A miner that was seen has been started, whatever the start command said.
        took = self.queued[minor] or self.runs[minor].seen
        return 0 if took and not invocation and not failed else NOT_STARTED

    def _why_down(self, minor: int) -> str:
        return ", ".join(f"{name} is {how}" for name, how in self.down[minor].items())

    def _stop(self, minors: set[int], now: float) -> None:
        if not minors:
            self.stops_fail_since = None
            return
        if self._systemctl("stop", sorted(minors)):
            self.stops_fail_since = None
            self.foreign.clear()
        elif self.stops_fail_since is None:
            self.stops_fail_since = now
        elif now - self.stops_fail_since >= 60:
            raise RuntimeError("cannot stop a miner; without this service systemd does")

    def _net_alone(self, card: Card, miner: dict | None, inside, units: dict) -> bool:
        """Whether a card's network is up, and no miner runs, starts or ends in it."""
        net = units.get(self._net_unit(card.minor))
        return bool(
            net
            and net["ActiveState"] == "active"
            and not net["Job"]
            and not card.running
            and inside is False
            and miner
            and _settled(miner)
        )

    def _end_networks(self, alone: set[int], now: float) -> None:
        """Asks systemd to end each network that has been up without a miner for NET_S,
        and again as often. A start that ends with a failed dependency leaves it up, and
        no miner starts while it is. Only miner units may be stopped from here: PartOf=
        in the network's unit takes it along, even if no miner runs. No miner is stopped
        by this, so it is not one of _stop(): a failure does not end the controller."""
        self.alone = {n: self.alone.get(n, [now, now]) for n in sorted(alone)}
        self.alone_told &= alone
        for minor, (since, _) in self.alone.items():
            if now - since >= NET_ALERT_S and minor not in self.alone_told:
                key, unit = f"net-{self.cards[minor].uuid}", self._net_unit(minor)
                waiting = len(self.queue)
                self.alert(
                    key,
                    f"card {minor} is not mined on: the network of its last run does "
                    f"not end. As root, `systemctl stop {unit}` ends it",
                )
                # Once, also if it stays for days; but only what this call has queued
                # is its alert. alert() holds the key back while that of an earlier
                # time waits and for a day after one was sent: this one is not lost.
                if len(self.queue) > waiting:
                    self.alone_told.add(minor)
        due = [n for n, (_, asked) in self.alone.items() if now - asked >= NET_S]
        if not due:
            return
        tried = self.clock()  # later than `now` if the tick was slow up to here
        if self._systemctl("stop", due) is False:  # in the next tick, then
            return
        for minor in due:
            times = self.alone[minor]
            if times[0] == times[1]:  # the first time; the next ones are not logged
                log(f"card {minor}: stop: the network of its last run has not ended")
            times[1] = tried

    def _start(self, starts: dict[int, Run]) -> None:
        if not starts:
            return
        for minor, run in starts.items():
            self.runs[minor] = run
            _write(self.permits / str(minor), run.permit + "\n")
        done = self._systemctl("start", starts)
        self.queued |= dict.fromkeys(starts, bool(done))
        if done is False:  # in the next tick, then
            for minor in starts:
                self.cards[minor].running = False
            self._remove_permits()

    # Power and heat

    def _guard_power(self, now: float, ended: dict) -> dict[int, str]:
        """The cards whose miner has to stop, and why. `self.renew` proposes those whose
        two unused minutes begin again, also one whose stop is already under way. That
        is every one of them, but for a miner that stops only because a supply cannot be
        read, and that for the first time in CALM_S: `self.spare` proposes those. The
        tick knows the rest: whether the miner was plainly running, what else stops it,
        whether somebody uses its card, and whether systemd takes the stop."""
        halts, renew, spare = {}, set(), set()
        everywhere = [card for card in self.cards.values() if card.running]
        # A spared stop that is still under way gets the two minutes if more comes on
        # top (a supply that begins not to be read, be it the same one after a good
        # reading), and so does one whose run has not ended as our stop ends it: killed.
        renew |= {n for n in self.spared if ended[n] not in (None, EVICTED)}
        self.spared &= {
            card.minor
            for card in everywhere
            if card.asked_stop and ended[card.minor] is None
        }
        if everywhere:
            self.mined_at = now
        for supply in self.supplies:
            mined = self._mined(supply)
            running = [card for card in mined if not card.asked_stop]
            stop = []
            begins = supply.begins()
            if supply.misses >= 2:
                why = f"{supply} cannot be read: {supply.why}"
                self.alert(
                    f"unread-{supply.name}", f"{why}. Nothing is mined meanwhile"
                )
                # Those on another supply, too: they draw from this one through the slot.
                stop = [card for card in everywhere if not card.asked_stop]
                again = {c.minor for c in stop if now - c.spared_at < CALM_S}
                spare |= {card.minor for card in stop} - again
                renew |= again | (self.spared if begins else set())
            elif supply.fresh and supply.loads[-1] > supply.watts:
                load = supply.loads[-1]
                why = f"{supply} was at {load:.0f} W of {supply.watts} W"
                if mined and load > FAR * supply.watts:
                    stop = running
                    renew |= {card.minor for card in mined} & self.spared
                elif now - supply.stopped_at >= SETTLE_S:
                    # Without a miner of its own: one that draws from it through the slot.
                    others = [card for card in everywhere if not card.asked_stop]
                    stop = sorted(
                        running or (others if not mined else []),
                        key=lambda card: card.draws[-1] if card.draws else 0,
                    )[-1:]
                if now - self.mined_at >= SETTLE_S:
                    text = f"{why}, and no miner runs: this is other work"
                    self.alert(f"overload-{supply.name}", text)
                renew |= {card.minor for card in stop}
            if stop:
                supply.stopped_at = now
                halts |= dict.fromkeys((card.minor for card in stop), why)
        self.renew, self.spare = renew, spare - renew
        return halts

    def _read(self, supply: Supply) -> None:
        """Looks at the process that reads the sensor, never waits for it, and starts the
        next. The driver asks the supply over USB: that takes 2 ms, but it can hang."""
        supply.fresh = False
        if supply.reader:
            code = supply.reader.poll()
            if code is None:
                supply.reader.kill()
                supply.killed = True
                supply.miss("its sensor does not answer")
                return
            if not supply.killed:
                supply.take(code, supply.reader.stdout.read())
            supply.reader.stdout.close()
            supply.reader = None
        files = glob.glob(supply.sensor)
        if len(files) != 1:
            supply.miss(f"{len(files)} files fit the name of its sensor")
            return
        supply.killed = False
        supply.reader = self.popen(
            ["/usr/bin/cat", files[0]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def _minors(self, supply: Supply) -> list[int]:
        return [n for n, card in self.cards.items() if card.uuid in supply.cards]

    def _mined(self, supply: Supply) -> list[Card]:
        cards = [self.cards[minor] for minor in self._minors(supply)]
        return [card for card in cards if card.running]

    def _watch_miners(self) -> None:
        """Keeps from a new sample what the guards need."""
        spent, self.good_at = self.started - self.good_at, self.started
        for card in self.cards.values():
            gpu = self.sample["gpus"].get(card.uuid)
            if gpu and card.running:
                card.draws.append(gpu["power"])
                card.hot = card.hot + 1 if gpu["temp"] >= HOT else 0
                more = min(spent, self.started - card.started_at)
                if not gpu["throttle"] & HEAT:
                    more = -more
                card.slowed_s = max(0, card.slowed_s + more)

    def _guard_heat(self) -> dict[int, str]:
        """The cards whose miner has to stop, and why."""
        halts = {}
        for minor, card in self.cards.items():
            if not card.running:
                continue
            if card.hot >= 2:
                halts[minor] = f"it was at {HOT} C or more"
            elif card.slowed_s >= HEAT_S:
                halts[minor] = "heat has slowed it down for two minutes"
            else:
                continue
            self.cooling.add(card.uuid)
            text = f"card {minor} is too hot to mine on: {halts[minor]}. It is tried "
            text += f"again after two minutes, if it is below {COOLED} C then"
            self.alert(f"heat-{card.uuid}", text)
        return halts

    def _hold(self, card: Card) -> str | None:
        """Why no miner may start on an unused card at the moment. The card stays free
        for everybody else."""
        gpus = self.sample["gpus"]
        temp = gpus[card.uuid]["temp"]
        if card.uuid in self.cooling and temp >= COOLED:
            return f"it is at {temp} C and has to cool down to below {COOLED} C"
        if not self.supplies:
            return None
        if not any(card.uuid in supply.cards for supply in self.supplies):
            return "host.json does not say which power supply feeds it"
        if self.bad_samples:  # the draws below are older than the load
            return f"no GPU sample: {self.sample_why}"
        limit = gpus[card.uuid]["limit"]
        for supply in self.supplies:
            more = limit if card.uuid in supply.cards else min(limit, SLOT_W)
            if why := self._no_room(supply, more, gpus):
                return why
        return None

    def _no_room(self, supply: Supply, more: float, gpus: dict) -> str | None:
        """Why this supply may not get a miner that draws so many watts from it."""
        if supply.misses:  # one is enough here: the load below would be an older one
            return f"{supply} cannot be read: {supply.why}"
        if len(supply.loads) < READINGS:
            return f"the load of {supply} is not known yet"
        # Every miner may still go up to the limit of its card; one that is on another
        # supply takes no more than SLOT_W of that from here. (At its limit it could still
        # take more through the slot and less through its cables. That is left to the
        # reserve between `watts` and what the supply can give.) One that is getting ready
        # draws little, so its lowest draw counts. In the first seconds none does: a
        # sample can already show what the load does not show yet.
        most = max(supply.loads) + more
        for other in self.cards.values():
            if not other.running:
                continue
            if other.uuid not in gpus:
                return f"the driver does not list card {other.minor}, but a miner runs"
            draw = min(other.draws) if len(other.draws) == READINGS else 0
            rest = max(0, gpus[other.uuid]["limit"] - draw)
            most += rest if other.uuid in supply.cards else min(rest, SLOT_W)
        if most > supply.watts:
            return (
                f"{supply} has no room for its miner: it could come to {most:.0f} W of "
                f"{supply.watts} W"
            )
        return None

    # What is on a card

    def _facts(self, inside: dict) -> Facts:
        def counting(where: str) -> list[Hold]:
            try:
                return clean(self.p, where)
            except OSError:  # cannot be removed, and launch refuses any that is there
                return holds(self.p, where)

        held = {w: counting(w) for w in (*map(str, self.cards), "maintenance")}
        claims = live_claims(Path(self.host["claims"]), self.p.boot_id)
        return Facts(
            lock_free={
                minor: lock_is_free(self.p.state / "cards" / str(minor))
                for minor in self.cards
                if inside[minor] is False
            },
            holds=held,
            claims=claims,
            paused=may_exist(self.host["pause"]),
            dpkg=dpkg_busy(self.p),
            sample=self.sample,
            bad_samples=self.bad_samples,
            sample_why=self.sample_why,
            miner_pids=self.miner_pids,
            wolf_waits_s=self._wolf_waits(claims, held),
        )

    def _wolf_waits(self, claims: list[str], held: dict) -> float | None:
        """Wolf writes its claim some seconds before the registration that names its
        cards, and does no GPU work in between."""
        if "wolf" not in claims or wolf_registered(self.p, held):
            self.wolf_waits_since = None
            return None
        if self.wolf_waits_since is None:
            self.wolf_waits_since = self.started
        return self.started - self.wolf_waits_since

    def _pids(self, minor: int) -> set[int]:
        unit = f"{SLICE}/{miner_unit(minor)}".lstrip("/")
        return set(map(int, _text(self.p.cgroup / unit / "cgroup.procs").split()))

    def _poll_sampler(self, now: float) -> None:
        """Looks at the running sampler, never waits for it, and starts the next."""
        if self.sampler:
            for minor in self.window:
                self.window[minor] |= self._pids(minor)
            code = self.sampler.poll()
            if code is None:
                if self.sampler_killed:
                    self._bad_sample("a killed sampler does not end")
                elif now - self.sampled_at > SAMPLER_S:
                    self.sampler.kill()
                    self.sampler_killed = True
                    self._bad_sample("the sampler hangs")
                return
            ended, self.sampler = self.sampler, None
            if not self.sampler_killed:
                # What a killed one has started may still hold the pipe open.
                self._take_sample(code, "" if code < 0 else ended.stdout.read())
            ended.stdout.close()
        if not lock_is_free(self.p.state / "sampler"):  # and none of ours is running
            self._bad_sample("maintenance")
            return
        mining = any(card.running for card in self.cards.values())
        if now - self.sampled_at >= (TICK_S if mining else 30) - 0.5:
            self.window = {minor: self._pids(minor) for minor in self.cards}
            self.sampler_killed, self.sampled_at = False, now
            self.sampler = self.popen(
                [str(SAMPLER)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                text=True,
            )

    def _bad_sample(self, why: str) -> None:
        self.bad_samples += 1
        self.sample_why = why

    def _take_sample(self, code: int, output: str) -> None:
        try:
            sample = json.loads(output)
            good = code == 0 and sample["ok"] is True and "gpus" in sample
            why = sample.get("why")
        except (ValueError, TypeError, KeyError):
            good, why = False, None
        if not good:
            return self._bad_sample(why or f"no answer, status {code}")
        self.sample, self.bad_samples = sample, 0
        self._watch_miners()
        for minor, mine in self.window.items():
            gpu = sample["gpus"].get(self.cards[minor].uuid, {"pids": []})
            # A miner's child can start and end between two looks at its cgroup.
            cgroup = f"{SLICE}/{miner_unit(minor)}"
            rest = {p for p in gpu["pids"] if mine and not lives_elsewhere(p, cgroup)}
            self.miner_pids[minor] = mine | rest
        if self.unknown:
            self._find_cards()

    def _read_slots(self) -> dict[str, int]:
        slots = gpu_slots(self.p)
        if any(self.slots.get(slot, minor) != minor for slot, minor in slots.items()):
            raise RuntimeError("the driver has given a card another number")
        return slots

    def _check_numbers(self) -> None:
        """A driver that is loaded again can number the GPUs in another order. Then each
        card would be judged by what runs on another one. It may not know the UUIDs yet,
        but it knows the slots."""
        self.slots |= self._read_slots()
        for uuid, minor in gpu_minors(self.p).items():
            for card in self.cards.values():
                if (card.uuid == uuid) != (card.minor == minor):
                    raise RuntimeError("the driver has given a card another number")

    def _out(self, card: Card, driver: str) -> str | None:
        """Why a card is taken out until a person, or a new driver, brings it back."""
        mark = self.state / "gpu-error" / card.uuid
        if may_exist(mark):
            return f"GPU error: {_text(mark).strip()}"
        if self._memory(card, driver) == "failed":
            return "its memory test failed: data of other programs stays readable"
        return None

    def _read_kernel_log(self, now: float) -> None:
        if now - self.log_read_at < 60:
            return
        # Once more in 15 s if this one fails: a card may be mined on after two minutes.
        self.log_read_at = now - 45
        cursor, since = self.journal["cursor"], self.journal["time"]
        place = ("-n", "0")
        if cursor:
            place = ("--after-cursor", cursor)
        elif since:
            place = ("--since", f"@{int(since)}")
        begin = self.wall()
        self.journal["time"] = since or begin  # in case this first one fails
        options = ("-k", "-q", "-o", "cat", "--show-cursor", "-g", "NVRM: Xid")
        done = self._command("journalctl", *options, *place)
        if not done:
            return
        if done.returncode and done.stderr:  # without lines it is 1 as well
            self._say("journal", f"journalctl: {done.stderr.strip()}")
            if "cursor" in done.stderr:  # it does not know ours
                self.journal["cursor"] = None
            return
        lines = done.stdout.splitlines()
        cursors = [line for line in lines if line.startswith("-- cursor: ")]
        if cursors:
            cursor = cursors[-1].removeprefix("-- cursor: ")
        self.journal |= {"cursor": cursor, "time": begin}
        self.log_read_at = now
        self._mark_errors(XID.findall(done.stdout))

    def _mark_errors(self, found: list) -> None:
        """Takes cards out for GPU errors: slot and number of each. The mark has the UUID,
        as the numbers of the cards can change. A card without one is not mined on, and
        its error waits until the driver says it."""
        waiting = dict(self.journal.get("nameless", []))
        found = [*waiting.items(), *found]
        found = [(s, n) for s, n in found if int(n) not in XID_OF_PROGRAMS]
        errors = dict(reversed(found))  # slot -> the first error of that card
        self.journal["nameless"] = [
            (slot, number)
            for slot, number in errors.items()
            if self.slots.get(slot) in self.unknown
            # Or no driver was loaded a moment ago, or is not yet.
            or (slot not in self.slots and (slot in waiting or not self.slots))
        ]
        for slot, number in errors.items():
            minor = self.slots.get(slot)
            if minor not in self.cards:
                continue
            uuid = self.cards[minor].uuid
            mark = self.state / "gpu-error" / uuid
            if may_exist(mark):
                continue
            _write(mark, f"Xid {number}\n")
            # By its UUID, as a restart comes before that and can change the numbers.
            short = uuid.removeprefix("GPU-")[:8]
            self.alert(
                f"gpu-error-{uuid}-{self.wall():.0f}",
                f"card {minor} ({short}): GPU error, Xid {number}. It does not mine "
                f"until `wangcoin-status --clear-error {short}`.",
            )

    # What should run

    def _idle_time(self, live: bool) -> float:
        text = os.environ.get(TEST_IDLE)
        if text is None:
            return IDLE_S
        if live and text.isdecimal() and int(text) >= 20:
            return int(text)
        why = "is less than 20" if live else "counts only while live-test exists"
        self._say(TEST_IDLE, f"error: {TEST_IDLE}={text!r} is ignored: it {why}")
        return IDLE_S

    def _decision(self, now: float, live: bool) -> Decision:
        if not (self.p.state / "enabled").exists():
            return Decision(None, "mining is switched off")
        file = self.p.state / "money/decision.json"
        decision = read_decision(file, self.wall(), live)
        if decision.valid or live:
            self.decided_at = now
        elif now - self.decided_at >= HOUR:
            text = "nothing is mined: no valid decision of the market job for an hour"
            self.alert("decision", text)
        for key, text in decision.alerts:
            if len(self.queue) < 10:  # they come again; the rest is for our own
                self.alert(key, text)
        return decision

    def _bar(self) -> str | None:
        """Why nothing is mined after this boot, whatever the market job says."""
        if self.held is not None and self.held == self._touched():
            return "the host has restarted 3 times in a day; wangcoin-start goes on"
        if "ready" in self.host:
            file = Path(self.host["ready"])
            # It is in /run, so in memory: reading it does not hang. A pipe could, or a
            # link to another place.
            said = _text(file) if file.is_file() and not file.is_symlink() else ""
            if said.partition("\n")[0].strip() != self.p.boot_id:
                return "the host's own check after its start has not passed"
        return None

    def _touched(self) -> int:
        """When wangcoin-start was called last."""
        with contextlib.suppress(FileNotFoundError):
            return (self.p.state / "enabled").stat().st_mtime_ns
        return 0

    def _watch_standstill(self, cards: dict, chosen: Decision) -> None:
        """One alert a day if cards could have earned for a day and have not, for whatever
        reason: a miner that fails, samples that fail, a forgotten registration. `chosen`
        is what the market job wants."""
        now, late, still = self.wall(), [], {}
        gpus = self.sample["gpus"] if self.sample and not self.bad_samples else {}
        rows = [(card.uuid, n, cards[n]) for n, card in self.cards.items()]
        nameless = {"doing": "", "why": "the driver does not say its UUID"}
        rows += [(f"card {n}", n, nameless) for n in sorted(self.unknown)]
        for name, minor, said in rows:
            pids = set(gpus.get(name, {"pids": []})["pids"])
            others = pids - self.miner_pids.get(minor, set())
            wanted = chosen.profile and (chosen.cards is None or minor in chosen.cards)
            # A miner that ends at once has never opened its GPU.
            if others or (pids and said["doing"] == "mining") or not wanted:
                continue
            still[name] = min(now, self.still.get(name, now))
            if now - still[name] >= DAY:
                late.append(f"card {minor} ({said['why']})")
        # Without a sample nobody can tell whether a card that is not here has gone.
        if chosen.profile and chosen.cards != frozenset() and not gpus:
            names = {name for name, *_ in rows}
            still |= {x: at for x, at in self.still.items() if x not in names}
        self.still = still
        if late:
            text = "not mined on for a day as it should be, and nobody else seen there"
            self.alert("still", f"{text}: {', '.join(late)}")

    def _watch_live_test(self, now: float, idle: bool) -> None:
        """`idle`: there is one, but its decision has ended. The market job stays off
        because of it, and nothing else would say that mining stands still."""
        begun = None
        if idle:
            with contextlib.suppress(FileNotFoundError):  # it is undone at this moment
                begun = (self.p.state / "live-test").stat().st_mtime
        if begun != self.left_behind[0]:
            self.left_behind = (begun, now)
        elif begun is not None and now - self.left_behind[1] >= LEFT_S:
            self.alert(
                f"live-test-{begun:.0f}",
                "a live test was left behind, and nothing is mined until it is undone: "
                "the next run of live.py does that first",
            )

    def _restarts(self, decision: Decision) -> set[int]:
        """The cards whose number has grown since the last decision."""
        seen, self.restarts = self.restarts, self.restarts | decision.restart
        return {n for n, number in decision.restart.items() if number > seen.get(n, 0)}

    def _want(self, card, decision, driver) -> tuple[str | None, int | None]:
        """The permit a card should run with, and the id of a live test."""
        if card.minor in decision.tests:
            test, args = decision.tests[card.minor]
            if test != self.tests.get(card.minor, {}).get("id"):
                return f"test {args}", test
        if decision.profile is None:
            return None, None
        if decision.cards is not None and card.minor not in decision.cards:
            return None, None
        memory = self._memory(card, driver)
        if memory in ("clean", "wipe"):
            return f"mine {decision.profile}", None
        wipe = " --wipe" if self.wipe.get(card.minor) == driver else ""
        return f"test residue{wipe}", None

    def _memory(self, card: Card, driver: str) -> str | None:
        """The verdict of the memory test for this card and driver; None: it is due."""
        record = _text(self.state / "residue" / str(card.minor)).split(" ")
        if len(record) == 3 and record[:2] == [card.uuid, driver]:
            return record[2].strip()
        return None

    def _finish(self, card: Card, code: int) -> None:
        """Keeps the result of a test."""
        minor, run = card.minor, self.runs[card.minor]
        if run.test is not None:
            self.tests[minor] = {"id": run.test, "exit": code}
        elif run.permit.startswith("test ") and code in (10, 11):
            wiped = run.permit.endswith(" --wipe")
            if code == 11 and not wiped:
                self.wipe[minor] = run.driver
            else:
                verdict = "failed" if code == 11 else "wipe" if wiped else "clean"
                record = f"{card.uuid} {run.driver} {verdict}\n"
                _write(self.state / "residue" / str(minor), record)
            if code == 11 and wiped:
                self.alert(
                    f"residue-{card.uuid}-{run.driver}",
                    f"card {minor} does not mine: its memory test failed. What other "
                    "programs left in GPU memory stays readable, even after wiping.",
                )
        else:
            return
        card.asked_stop = True  # a test that ends is no failure

    # Reports

    def _status(self, card, seen, out, used, want, hold, decision, idle_s) -> dict:
        now, profile = self.started, None
        idle = 0 if card.idle_since is None else now - card.idle_since
        runs = card.running and not card.asked_stop  # with the permit it should have
        starts = card.started_at == now and self.queued.get(card.minor)
        doing = "waiting"
        if seen.used:
            doing, why = "out" if out else "used", seen.used
        elif want is None:
            doing, why = "off", decision.why
            if decision.profile:
                why = f"card {card.minor} is not one of those to mine on now"
        elif runs and not (starts or seen.populated):
            why = "its miner has yet to start"
        elif runs and want.startswith("mine "):
            doing, why, profile = "mining", decision.why, decision.profile
        elif runs:
            why = f"runs `{want}`"
            if want.startswith("test residue"):
                why = "tests whether GPU memory is cleared between programs"
        elif seen.populated is not False:
            why = "its miner is ending"
        elif now < card.blocked_until:
            wait = (card.blocked_until - now) / 60
            why = f"failed {card.fails} times in a row, next try in {wait:.0f} min"
        elif idle < idle_s:
            why = f"unused for {idle:.0f} of {idle_s:.0f} s"
            if card.halted:
                why += f"; its miner was stopped: {card.halted}"
            if card.kept_out:
                why += f"; its last start never ran: {self._why_down(card.minor)}"
        elif hold:
            why = hold
        elif self.wolf_waits_since is not None:
            why = "Wolf is starting and has yet to register its cards"
        else:
            why = "the network of its last run is ending"
        self._note_use(card, "test" if profile == TEST_PROFILE else doing, used)
        gpu = {}
        if self.sample and not self.bad_samples:
            gpu = self.sample["gpus"].get(card.uuid, {})
        said = {"doing": doing, "why": why, "idle_s": round(idle), "profile": profile}
        said["uuid"] = card.uuid
        return said | {key: gpu.get(key) for key in ("power", "temp", "throttle")}

    def _write_status(self, found: dict, decision, chosen, idle_s, live: bool) -> None:
        cards = {n: self._status(*what, decision, idle_s) for n, what in found.items()}
        self._watch_standstill(cards, chosen)
        if not live:
            self.tests.clear()
        for minor, test in self.tests.items():
            cards.setdefault(minor, {})["test"] = test
        self._end_hour()  # just before the file that says which hour goes on
        # For `wangcoin-status --free`. After one failed sample a miner may go on, but
        # nobody can tell that a card is free.
        doubt = f"no GPU sample: {self.sample_why}" if self.bad_samples else None
        content = {
            "time": self.wall(),
            "cards": {str(minor): card for minor, card in cards.items()},
            "used": {uuid: used or doubt for uuid, used in self.used.items()},
            "supplies": [
                {
                    "name": supply.name,
                    "watts": supply.watts,
                    "load": round(supply.loads[-1]) if supply.loads else None,
                    "cards": self._minors(supply),
                    "why": supply.why if supply.misses >= 2 else None,
                }
                for supply in self.supplies
            ],
            "hour": self.hour,
            "journal": self.journal,
            "still": self.still,
            "cooling": sorted(self.cooling),
        }
        _write(self.state / "status.json", json.dumps(content) + "\n")

    def _this_hour(self) -> int:
        return int(self.wall() // HOUR * HOUR)

    def _note_use(self, card: Card, doing: str, used: str | None) -> None:
        gpu = {}
        if self.sample and not self.bad_samples:
            gpu = self.sample["gpus"].get(card.uuid, {})
        part = "idle_s"
        if doing == "mining":
            part = "mining_s"
        elif used:
            part = "held_idle_s" if gpu.get("util") == 0 else "used_s"
        self.uses[card.minor] = (part, gpu.get("temp"), bool(gpu.get("throttle")))

    def _account(self, now: float) -> None:
        """Adds the time since the last tick to what each card was then doing."""
        spent, self.last_tick = now - self.last_tick, now
        text = _text(self.p.cgroup / SLICE[1:] / "cpu.pressure")
        pressure = re.search(r"^some .*avg300=([0-9.]+)", text, re.MULTILINE)
        starved = pressure is not None and float(pressure[1]) > 20
        for minor, (part, temp, throttled) in self.uses.items():
            uuid, lines = self.cards[minor].uuid, self.hour["cards"]
            line = lines.get(str(minor))
            if not line or line.get("uuid") != uuid:
                # `mixed`: the number was another card's in this hour, too. The pool has
                # credited the work of both to it.
                zeros = dict.fromkeys((*PARTS, *TIMES), 0)
                line = {"uuid": uuid, "mixed": bool(line), "temp_max": None, **zeros}
                lines[str(minor)] = line
            line[part] += spent
            line["throttle_s"] += spent * throttled
            line["starved_s"] += spent * starved
            if temp is not None:
                line["temp_max"] = max(temp, line["temp_max"] or temp)

    def _end_hour(self) -> None:
        if self.hour["hour"] == self._this_hour():
            return
        text = ""
        for minor, line in self.hour["cards"].items():
            times = {key: round(line[key]) for key in PARTS}
            whole = {"hour": self.hour["hour"], "minor": int(minor), **times}
            whole |= {"uuid": line.get("uuid"), "mixed": line.get("mixed", False)}
            whole["temp_max"] = line["temp_max"]
            whole["throttle_s"] = round(line["throttle_s"])
            whole["starved"] = line["starved_s"] >= HOUR / 2
            text += json.dumps(whole) + "\n"
        with (self.state / "hours.jsonl").open("ab", buffering=0) as file:
            size = file.tell()
            if file.write(text.encode()) != len(text):  # the disk is full
                file.truncate(size)
                raise OSError("cannot write hours.jsonl")
        self.hour = {"hour": self._this_hour(), "cards": {}}

    def _note_start(self) -> None:
        """Alerts at the third start in a day that nobody asked for. Once the host itself
        has restarted 3 times in a day, nothing is mined until wangcoin-start: maybe it is
        mining that brings it down."""
        file = self.state / "starts.json"
        old = _load(file)
        starts, self.held = old.get("starts", []), old.get("held")
        touched = self._touched()
        cause = [self.p.boot_id, touched]
        before = starts[-1]["cause"] if starts else None
        start = {"time": self.wall(), "cause": cause, "planned": before != cause}
        start["rebooted"] = before is not None and before[0] != cause[0]
        starts = [x for x in starts if abs(start["time"] - x["time"]) < DAY] + [start]
        recent = [start for start in starts if start["cause"][1] == touched]
        if sum(start.get("rebooted", False) for start in recent) >= 3:
            self.held = touched
            self.alert(
                "boots",
                "the host has restarted 3 times in a day. In case mining is the reason, "
                "nothing is mined now; wangcoin-start goes on",
            )
        _write(file, json.dumps({"starts": starts, "held": self.held}) + "\n")
        if sum(not start["planned"] for start in starts) >= 3:
            self.alert(
                "restarts",
                "the controller has restarted 3 times in a day: it fails or hangs, and "
                "nothing is mined meanwhile (journalctl -u wangcoin)",
            )

    # Alerts

    def _say(self, about: str, text: str) -> None:
        """Logs a text once, until something else is said about the same thing."""
        if self.said.get(about) != text:
            self.said[about] = text
            log(text)

    def alert(self, key: str, text: str) -> None:
        """Queues an alert. The same key is sent once in 24 hours."""
        if abs(self.wall() - self.sent.get(key, float("-inf"))) < DAY:
            return
        if any(entry["key"] == key for entry in self.queue):
            return
        self._say(f"alert {key}", f"alert: {text}")
        if len(self.queue) < 40:  # more than there are different ones in a night
            self.queue.append({"key": key, "text": text, "time": self.wall()})
            self._save_alerts()

    def _save_alerts(self) -> None:
        now = self.wall()
        self.sent = {key: t for key, t in self.sent.items() if abs(now - t) < DAY}
        content = {"queue": self.queue, "sent": self.sent}
        _write(self.state / "alerts.json", json.dumps(content) + "\n")

    def _send_alerts(self, now: float) -> None:
        """Looks at the alert command that runs, never waits for it, starts the next."""
        if self.sending:
            key, child, since = self.sending
            status = child.poll()
            if status is None:
                if now - since >= ALERT_S:
                    child.kill()
                return
            self.sending = None
            self._sent(key, status == 0, now)
        if self._is_quiet():
            return
        for entry in self.queue:
            key = entry["key"]
            if now < self.retry_at.get(key, now):
                continue
            text = entry["text"]
            if self.wall() - entry["time"] > LATE_S:
                at = self._local(entry["time"])
                text += f" (this was at {at:%-I:%M %p %Z on %A})"
            silent = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            try:
                child = self.popen([*self.host["alert"], text], **silent)
            except OSError as error:
                self._say("host-alert", f"cannot send alerts: {error}")
                self._sent(key, False, now)
            else:
                self.sending = (key, child, now)
            return

    def _is_quiet(self) -> bool:
        """Whether alerts have to wait: `quiet` in host.json is from when to when."""
        begin, end = self.host.get("quiet", ("", ""))
        clock = f"{self._local(self.wall()):%H:%M}"
        if begin <= end:
            return begin <= clock < end
        return clock >= begin or clock < end

    def _local(self, when: float) -> datetime:
        """In the time zone of `zone` in host.json, or else the host's."""
        return datetime.fromtimestamp(when, UTC).astimezone(self.zone)

    def _sent(self, key: str, done: bool, now: float) -> None:
        if not done:
            self.retry_at[key] = now + ALERT_RETRY_S
            return
        self.retry_at.pop(key, None)
        self.queue = [entry for entry in self.queue if entry["key"] != key]
        self.sent[key] = self.wall()
        self._save_alerts()


def loop(controller, clock=time.monotonic, sleep=time.sleep) -> None:
    while True:
        due = clock() + TICK_S
        controller.tick()
        sleep(max(0, due - clock()))


def main() -> None:
    host = json.loads(Path("/etc/wangcoin/host.json").read_text())
    controller = Controller(
        Paths(), host, run, subprocess.Popen, time.monotonic, time.time
    )
    notify("READY=1", wait=True)
    loop(controller)


if __name__ == "__main__":
    main()
