#!/usr/bin/python3 -I
"""Decides every 3 seconds which cards may mine, and starts and stops their miners.

A miner runs only on a card that nothing else has used for ten minutes, and only with
the permit written here just before its start. systemd binds every miner to this
service: when it ends or hangs, the miners end. So a tick that fails is not caught.
"""

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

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
IDLE_S = 600
HOUR, DAY = 3600, 86400
COMMAND_S = 3  # for each command, and none is started
BUDGET_S = 10  # once a tick has taken this long
SAMPLER = Path(__file__).with_name("sampler.py")
SAMPLER_S = 5
ALERT_S, ALERT_RETRY_S = 20, 600
LEFT_S = 600  # that a live test may be without a decision
WOLF_S = 60  # that running miners go on after Wolf's claim, until it names its cards
SLICE = "/wangcoin.slice"
TEST_IDLE = "WANGCOIN_TEST_IDLE_S"
# Taken out of the environment: systemctl would report to it as well, and systemd
# logs every message that is not from this process.
NOTIFY_SOCKET = os.environ.pop("NOTIFY_SOCKET", None)
PARTS = ("mining_s", "used_s", "held_idle_s", "idle_s")  # of an hour of a card
TIMES = ("throttle_s", "starved_s")
TEST_PROFILE = "fake"  # earns nothing: the market job must not expect a payout for it

NOT_STARTED = 256  # no exit status: the service never ran
# LogNamespace= makes the miners need these two.
JOURNAL = [f"systemd-journald{kind}@{'wangcoin'}.socket" for kind in ("", "-varlink")]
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
        card.idle_since = None
    elif card.idle_since is None:
        card.idle_since = now
    if card.running and seen.exit_code is not None:
        _ended(card, seen, now)
    if card.running and now - card.started_at >= HOUR:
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
    return "start"


def _ended(card: Card, seen: Seen, now: float) -> None:
    if not card.asked_stop and not seen.used:
        card.idle_since = now
        fast = now - card.started_at < 60 and seen.exit_code not in REFUSED
        if fast or seen.exit_code in BROKEN:
            card.fails += 1
            if card.fails >= 3:
                card.blocked_until = now + min(1800 * 2 ** (card.fails - 3), 14400)
    card.running = card.asked_stop = False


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
        self.wolf_waits_since: float | None = None

        self.sampler = None
        self.sampler_killed = False
        self.sampled_at = float("-inf")
        self.window: dict[int, set[int]] = {}  # miners' pids while the sampler runs
        self.sample, self.bad_samples, self.sample_why = None, 0, ""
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
        self.uses: dict[int, tuple] = {}  # what each card did since the last tick
        self.last_tick = clock()

        alerts = _load(self.state / "alerts.json")
        self.queue: list[dict] = alerts.get("queue", [])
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
        live = (self.p.state / "live-test").exists()
        idle_s = self._idle_time(live)
        decision = self._decision(now, live)
        self._watch_live_test(now, live and not decision.valid)
        self.foreign |= self._foreign_permits()
        restart = self.foreign | self._restarts(decision)

        units = self._show()
        driver = driver_version(self.p)
        inside = {n: populated(self.p, f"{SLICE}/{miner_unit(n)}") for n in self.cards}
        ended = {n: self._exit_code(n, units, inside[n]) for n in self.cards}
        facts = self._facts(inside)
        sampled = only_sampled(facts)
        stops, starts, found = set(self.foreign), {}, {}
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
            if card.running and code is None:
                may_start = want == self.runs[minor].permit and minor not in restart
            else:
                may_start = (
                    want is not None
                    and minor not in self.foreign
                    and unit is not None
                    and _settled(unit)
                )
            if facts.wolf_waits_s is not None and not inside[minor]:
                may_start = False  # nor may a start that systemd has only queued
            net_active = self._net_active(minor, units)
            seen = Seen(out or used, inside[minor], net_active, code)
            fails = card.fails
            order = step(card, seen, now, may_start, idle_s if test is None else 0)
            if order == "start":
                starts[minor] = Run(want, test, driver, unit["InvocationID"])
                log(f"card {minor}: start `{want}`")
            elif order == "stop":
                stops.add(minor)
                why = seen.used or (f"for `{want}`" if want else decision.why)
                self._say(f"card {minor}", f"card {minor}: stop: {why}")
            if 3 <= card.fails != fails and code in BROKEN:
                text = f"card {minor} does not mine: {card.fails} failures in a row, "
                self.alert(f"broken-{minor}", f"{text}the last one: {BROKEN[code]}")
            self.used[card.uuid] = seen_used
            found[minor] = (card, seen, bool(out), used, want)
        self._remove_permits()
        self._stop(stops, now)
        self._start(starts)
        self._read_kernel_log(now)
        self._write_status(found, decision, idle_s, live)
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
        """The state of every miner and what it needs, by name; {} if it failed."""
        names = []
        for n in self.cards:
            names += [miner_unit(n), self._net_unit(n), f"wangcoin-fwd-*@{n}.socket"]
        if not names:
            return {}
        names += JOURNAL
        keys = "Id,ActiveState,Job,InvocationID,ExecMainCode,ExecMainStatus,Result"
        done = self._command("systemctl", "show", "-p", keys, *names)
        units = {}
        for block in done.stdout.strip().split("\n\n") if done else []:
            unit = dict(line.partition("=")[::2] for line in block.splitlines())
            units[unit["Id"]] = unit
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
        if not self.cards[minor].running or inside is not False:
            return None
        if unit is None or not _settled(unit):
            return None
        code = int(unit["ExecMainCode"])  # as in waitid(): 1 exited, 2 and 3 killed
        status = int(unit["ExecMainStatus"])
        invocation, before = unit["InvocationID"], self.runs[minor].before
        ran = code and invocation not in ("", before)
        # The sandbox shows the permit: without it systemd cannot set it up, and says 226.
        if not ran or (code, status) == (1, 226):
            if not (self.permits / str(minor)).exists():
                return 77
        if ran:
            if code == 1:
                return status
            return 128 + status if unit["Result"] == "oom-kill" else -status
        # systemd forgets a unit that ended with 0, and one that never ran. If that is
        # because something it needs failed, that is still there as `failed`.
        needs = (self._net_unit(minor), f"@{minor}.socket", *JOURNAL)
        failed = any(
            unit["ActiveState"] == "failed"
            for name, unit in units.items()
            if name.endswith(needs)
        )
        return (
            0 if self.queued[minor] and not invocation and not failed else NOT_STARTED
        )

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
        self._read_slots()
        for uuid, minor in gpu_minors(self.p).items():
            for card in self.cards.values():
                if (card.uuid == uuid) != (card.minor == minor):
                    raise RuntimeError("the driver has given a card another number")

    def _out(self, card: Card, driver: str) -> str | None:
        """Why a card is taken out until a person, or a new driver, brings it back."""
        mark = self.state / "gpu-error" / str(card.minor)
        if may_exist(mark):
            return f"GPU error: {_text(mark).strip()}"
        if self._memory(card, driver) == "failed":
            return "its memory test failed: data of other programs stays readable"
        return None

    def _read_kernel_log(self, now: float) -> None:
        if now - self.log_read_at < 60:
            return
        self.log_read_at = now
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
        self.journal = {"cursor": cursor, "time": begin}
        for slot, number in XID.findall(done.stdout):
            minor = self.slots.get(slot)
            mark = self.state / "gpu-error" / str(minor)
            ours = minor in self.cards or minor in self.unknown
            if int(number) in XID_OF_PROGRAMS or not ours or may_exist(mark):
                continue
            _write(mark, f"Xid {number}\n")
            self.alert(
                f"gpu-error-{minor}-{self.wall():.0f}",
                f"card {minor}: GPU error, Xid {number}. It does not mine until "
                f"`wangcoin-status --clear-error {minor}`.",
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
                    f"residue-{minor}-{run.driver}",
                    f"card {minor} does not mine: its memory test failed. What other "
                    "programs left in GPU memory stays readable, even after wiping.",
                )
        else:
            return
        card.asked_stop = True  # a test that ends is no failure

    # Reports

    def _status(self, card, seen, out, used, want, decision, idle_s) -> dict:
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
        elif self.wolf_waits_since is not None:
            why = "Wolf is starting and has yet to register its cards"
        else:
            why = "the network of its last run is ending"
        self._note_use(card, "test" if profile == TEST_PROFILE else doing, used)
        return {"doing": doing, "why": why, "idle_s": round(idle), "profile": profile}

    def _write_status(self, found: dict, decision, idle_s, live: bool) -> None:
        cards = {n: self._status(*what, decision, idle_s) for n, what in found.items()}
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
            "hour": self.hour,
            "journal": self.journal,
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
            blank = {"temp_max": None, **dict.fromkeys((*PARTS, *TIMES), 0)}
            line = self.hour["cards"].setdefault(str(minor), blank)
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
        """Alerts at the third start in a day that nobody asked for."""
        file = self.state / "starts.json"
        starts = _load(file).get("starts", [])
        enabled = self.p.state / "enabled"  # wangcoin-start touches it
        touched = enabled.stat().st_mtime_ns if enabled.exists() else 0
        cause = [self.p.boot_id, touched]
        planned = not starts or starts[-1]["cause"] != cause
        now = self.wall()
        starts = [start for start in starts if abs(now - start["time"]) < DAY]
        starts.append({"time": now, "cause": cause, "planned": planned})
        _write(file, json.dumps({"starts": starts}) + "\n")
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
        if len(self.queue) < 20:
            self.queue.append({"key": key, "text": text})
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
        for entry in self.queue:
            key = entry["key"]
            if now < self.retry_at.get(key, now):
                continue
            quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            try:
                child = self.popen([*self.host["alert"], entry["text"]], **quiet)
            except OSError as error:
                self._say("host-alert", f"cannot send alerts: {error}")
                self._sent(key, False, now)
            else:
                self.sending = (key, child, now)
            return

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
