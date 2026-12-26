#!/usr/bin/python3 -I
"""Live tests of an installed wangcoin, for a run that somebody attends.

usage: live.py list
       live.py run [--profile NAME] [--alerts] [--agreed] CASE...
       live.py all [--profile NAME] [--alerts] [--agreed] [--skip CASE]...
       live.py boot prepare|check
       live.py undo

It puts miners on every card, has GPU jobs, the LLM, ComfyUI and Wolf drive them away,
and kills what it has started: tell the owner before. It starts only if nobody else uses
a GPU and local/live-ok was touched today by whoever attends. When somebody comes to
need a GPU during a case, the case ends at once with SKIP. No case begins that could last
until the nightly upgrade, at 4:00 AM, or while that is going on.

Alerts: wangcoin's own go to the command that `alert` in the installed host.json names;
set another one for a run. But in no-scope, no-registration and unkillable gpu-yield itself
sends some, straight to the owner: those cases are skipped without --alerts.

In the end comfy-edit stops the photo editor, which deletes all that is in it, and wolf
and wolf-dead stop Wolf. Somebody may have begun to use them just before. install-race
uninstalls wangcoin and installs it again: the miners' journal goes, and whatever somebody
has added or changed by hand. All these are skipped without --agreed, for which the users
of the two services and whoever looks after wangcoin have to agree.

Each case prints PASS, FAIL or SKIP. The figures go to local/live-results/. After every
case, and also after Ctrl-C, the host is put back as it was; if that fails the run ends.
After a kill -9 a guardian does it, a user service that waits for the end of the run. Its
words: journalctl --user -u 'undo-wangcoin-live*'. `undo` does the same by hand, and the
next run does it first. What may be somebody's by now, such as a service that was started
again, they leave alone and name. Exit status: 0 no case failed, 1 one did, 2 not started
or not undone.

`boot prepare` goes right before a reboot, `boot check` within four hours after it.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import random
import re
import shutil
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
import traceback
import wave
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True
ME = Path(__file__).resolve()
REPO = ME.parents[2]
sys.path.insert(0, str(REPO / "src"))

from wangcoin import cards  # noqa: E402
from wangcoin.controller import IDLE_S, read_decision  # noqa: E402

LOCAL = REPO / "local"
WORK = LOCAL / "live-work"
OPT = Path("/opt/wangcoin")
ETC_UNITS, ETC = Path("/etc/systemd/system"), Path("/etc/wangcoin")
UNITS = Path("/run/systemd/system")  # what is in there is gone after a reboot
IDLE = 20  # seconds unused after which the controller starts a miner in most cases
AHEAD = 4 * 3600 - 60  # the controller takes no decision for longer
REAL_LIMIT = 1800
ROUNDS, RACES, RESTARTS = 30, 1000, 15
NIGHTLY = 4  # o'clock, when cron starts the nightly upgrade
MARGIN = (
    3600  # seconds between the end of a case, at the latest, and that: for a cleanup
)
ALLOC = 22  # GiB of the 24 of a card: possible only once its miner is gone
LLM_STAND_IN = "wangcoin-live-llm.service"
LATE_START = "wangcoin-live-start@{}.service"
RULE = "/etc/polkit-1/rules.d/49-wangcoin.rules"
SO_NETNS_COOKIE = (
    71  # from the kernel's asm-generic/socket.h; Python has no name for it
)
QUIET = ["/usr/bin/logger", "-t", "wangcoin-alert", "--"]  # wakes nobody
MARK = "WANGCOIN_LIVE"  # in the environment of all that is started here
CONTROLLER, MARKET = "wangcoin.service", "wangcoin-market.service"
TIMER = "wangcoin-market.timer"
MINERS = "/wangcoin.slice"


class Failed(Exception):
    """The case did not pass."""


class Skipped(Exception):
    """The case cannot be run now."""


class Refused(Exception):
    """The run cannot start, or not go on."""


class Stopped(BaseException):
    """Ctrl-C, TERM or HUP, or a case that has used up its time (ALRM)."""


def say(text: str) -> None:
    """To whoever attends. If nobody can read it any more, that must stop no cleanup."""
    with contextlib.suppress(OSError):
        print(text, file=sys.stderr, flush=True)


# --- signals: they interrupt a case, never a cleanup

HOLD = False  # during a cleanup
LATER = None  # the signal that came meanwhile


def on_signal(number, _):
    global HOLD, LATER
    if HOLD:
        LATER = LATER or number
        say("cleaning up first")
        return
    HOLD = True  # until the cleanup that now follows has ended
    raise Stopped(number)


def hold_signals(on: bool) -> None:
    global HOLD, LATER
    HOLD = on
    if not on and LATER:
        number, LATER = LATER, None
        on_signal(number, None)


# --- commands and processes


def run(*argv, seconds=60, ok=(0,), text=None, **options):
    """Runs a command to its end. Without a status in `ok` it fails; None: any will do."""
    words = [str(word) for word in argv]
    name = Path(words[len(SUDO) + 1 if words[0] == "sudo" else 0]).name
    child = subprocess.Popen(
        words,
        stdin=subprocess.DEVNULL if text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,  # Ctrl-C is for this program alone
        env=os.environ | {MARK: "1"},  # if this one is killed, kill_ours() ends it
        **options,
    )
    try:
        out, err = child.communicate(text, timeout=seconds)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(PermissionError):  # sudo's is not ours to kill
            child.kill()
        raise Failed(f"{name} did not end within {seconds:g} s") from None
    except Stopped:  # nothing half done may go on behind the cleanup's back
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.communicate(timeout=seconds)
        raise
    if ok is not None and child.returncode not in ok:
        why = (err.strip() or out.strip()).rpartition("\n")[2]
        raise Failed(f"{name} ended with {child.returncode}: {why}")
    return subprocess.CompletedProcess(words, child.returncode, out, err)


# Nobody but root can end what sudo has started: so it gets its limit from `timeout`.
SUDO = ("sudo", "-n", "timeout", "--kill-after=30")


def root(*argv, seconds=60, **options):
    return run(*SUDO, seconds, *argv, seconds=seconds + 45, **options)


def environment(more: dict) -> dict:
    """Ours without what would steer a GPU job, and with a mark by which kill_ours()
    finds the process and all it starts."""
    steers = ("CUDA_", "GPU_JOB", "GPU_YIELD", "WHISPER_", "SSH_ORIGINAL_COMMAND")
    own = {name: x for name, x in os.environ.items() if not name.startswith(steers)}
    return own | {MARK: "1"} | more


class Job:
    """A process in the background. Its lines are kept with the seconds since its start."""

    def __init__(self, *argv, env=None, stdin=subprocess.DEVNULL, stderr=None):
        self.name = Path(str(argv[0])).name
        self.begin, self.lines = time.monotonic(), []
        self.process = subprocess.Popen(
            [str(word) for word in argv],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if stderr is None else stderr,
            text=True,
            errors="replace",
            env=environment(env or {}),
            start_new_session=True,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.append((time.monotonic() - self.begin, line.rstrip("\n")))

    def find(self, start: str) -> tuple[float, str] | None:
        """When it wrote the first line that begins so, and the rest of that line."""
        for at, line in list(self.lines):
            if line.startswith(start):
                return at, line[len(start) :]
        return None

    def until(self, start: str, seconds: float) -> tuple[float, str]:
        def there():
            ended = self.process.poll() is not None
            if ended:
                self.reader.join(1)
            return self.find(start) or (ended and self.why())

        found = wait_until(there, seconds, f"{self.name}: a line {start!r}")
        if isinstance(found, str):
            raise Failed(found)
        return found

    def end(self, seconds: float) -> int:
        """Waits for its end. Returns the exit status."""
        wait_until(lambda: self.process.poll() is not None, seconds, f"{self.name} end")
        self.reader.join(1)
        return self.process.returncode

    def good(self, seconds: float) -> None:
        if self.end(seconds):
            raise Failed(self.why())

    def why(self) -> str:
        last = self.lines[-1][1] if self.lines else "without a word"
        return f"{self.name} ended with {self.process.returncode}: {last}"


WATCH = None  # during a case: ends it if somebody else has come to need a GPU


def look() -> None:
    """In every loop of a case."""
    if WATCH:
        WATCH()


def wait_until(condition, seconds: float, what: str):
    """Returns what `condition` returns as soon as that is true."""
    end = time.monotonic() + seconds
    while not (found := condition()):
        if time.monotonic() >= end:
            raise Failed(f"{what}: not within {seconds:g} s")
        look()
        time.sleep(0.2 if seconds > 1 else 0.02)
    return found


def _stat(pid: int) -> list[str]:
    """State, parent and so on, from /proc/PID/stat; [] if there is no such process."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return []


def alive(pid: int) -> bool:
    return _stat(pid)[:1] not in ([], ["Z"], ["X"])


def lineage(worker: int, launcher: int) -> list[int]:
    """The processes from a launcher down to its worker, without the worker."""
    found, pid = [], worker
    while pid != launcher:
        above = _stat(pid)
        if not above or int(above[1]) <= 1:
            raise Failed("the worker is no descendant of its launcher")
        pid = int(above[1])
        found.insert(0, pid)
    return found


def kill(pid: int, number: int = signal.SIGKILL) -> None:
    with contextlib.suppress(ProcessLookupError):
        try:
            os.kill(pid, number)
        except PermissionError:
            root("kill", f"-{int(number)}", pid, ok=None)


def cgroup_of(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cgroup").read_text().strip().removeprefix("0::")
    except (FileNotFoundError, ProcessLookupError):
        return ""


def name_of(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except (FileNotFoundError, ProcessLookupError):
        return ""


def running(cgroup: Path, n: int, name_of=name_of) -> list[int]:
    """The processes of a miner that has its card's lock. A start that is refused is in
    its cgroup for a moment too: systemd's child, then flock."""
    file = cgroup / MINERS[1:] / cards.miner_unit(n) / "cgroup.procs"
    try:
        pids = list(map(int, file.read_text().split()))
    except OSError:
        return []
    starting = r"|flock|\(.*|systemd-exec.*"  # "": it has just ended
    return [pid for pid in pids if not re.fullmatch(starting, name_of(pid))]


def miner_unit_text() -> str:
    return (ETC_UNITS / "wangcoin-miner@.service").read_text()


def own_address() -> str:
    from wangcoin import sources

    return sources.own_address("pearl")


def host_zone() -> ZoneInfo:
    """The one cron goes by, whatever TZ says here."""
    with open("/etc/localtime", "rb") as file:
        return ZoneInfo.from_file(file)


def run_lock(host: dict) -> Path:
    """The one that an upgrade of the host's packages holds."""
    return next(Path(x) for x in host["install_locks"] if Path(x).name == "run.lock")


def gate_place(work: Path) -> str:
    """Where the real sudo is mounted for a copy of an upgrade script, and nowhere else."""
    return f"{work}/gate/sudo"


def saved_file() -> Path:
    """What to undo. It exists from the first change until everything is undone."""
    return WORK / "state.json"


def write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.new")
    new.write_text(text)
    new.chmod(mode)
    new.replace(path)
    return path


# One command, which goes on to its end even if this program is killed.
PLACE = 'install -o "$1" -g "$1" -m 644 /dev/stdin "$2.live" && mv -T "$2.live" "$2"'


def write_root(path: Path, text: str, owner: str = "root") -> None:
    root("sh", "-c", PLACE, "sh", owner, path, text=text)


# --- the host under test


class Live:
    """What the cases share. mine(), wait_until() and cleanup() are the main parts."""

    def __init__(self, profile: str = "fake"):
        self.p = cards.Paths()
        self.host = json.loads((LOCAL / "host.json").read_text())
        self.gpu_yield = Path(self.host["gpu_yield"])
        self.gpu_job = self.gpu_yield.with_name("gpu-job")
        self.gputest = OPT / "bin/gputest"
        self.profile, self.real = profile, profile != "fake"
        self.allowed: set[int] | None = None  # the cards a real profile may use
        self.limit: float | None = None  # epoch until which it may be mined
        self.mined = False
        self.money = self.p.state / "money"
        self.idle: int | None = None
        self.wish: dict = {}
        self.number = int(time.time())  # of tests and restarts; only ever grows
        self.saved: dict = {}
        self.figures: dict = {}
        self.cards: dict[int, str] = {}  # minor -> UUID
        self.boot: dict = {}  # what `boot prepare` has noted
        self.alerts = False  # whether gpu-yield may send some to the owner
        self.agreed = False  # whether the cases with `agreed` may be run
        self.earlier = False  # whether this cleans up after a run that was killed
        self.copy: Job | None = None  # of an upgrade script
        self.look_at = 0.0
        self.find_cards()

    def lock_files(self) -> set[int]:
        folder = self.p.state / "cards"
        return {int(x.name) for x in folder.iterdir()} if folder.is_dir() else set()

    def find_cards(self) -> None:
        there = {n: uuid for uuid, n in cards.gpu_minors(self.p).items()}
        self.cards = {n: there[n] for n in sorted(there.keys() & self.lock_files())}

    def odd_cards(self) -> str | None:
        installed = self.lock_files()
        odd = installed ^ set(cards.gpu_minors(self.p).values())
        odd |= installed ^ self.cards.keys()  # looked up a moment before
        what = "the driver and the installed wangcoin do not have the same cards"
        return f"{what}: card {min(odd)}" if odd else None

    # Whether a run may start

    def strangers(self) -> str | None:
        """Who else uses a GPU, or is about to."""
        if cards.dpkg_busy(self.p):
            return "a package transaction runs"
        if claims := cards.live_claims(Path(self.host["claims"]), self.p.boot_id):
            return f"there is a GPU claim: {claims[0]}"
        if os.path.lexists(self.host["pause"]):
            return "GPU work is announced (whisper-job's pause file)"
        for name in self.host["install_locks"]:
            if os.path.lexists(name) and not cards.lock_is_free(Path(name)):
                return f"{name} is held: a GPU job or an upgrade runs"
        if reserved := self.reserved(lambda hold: False):
            return reserved
        for n in self.cards:
            file = self.p.state / "cards" / str(n)
            if not self.busy(n) and not cards.lock_is_free(file):
                return f"somebody holds the lock of card {n}"
        return self._fuser()

    def reserved(self, is_ours) -> str | None:
        for place in [*map(str, self.cards), "maintenance"]:
            for hold in self.counting(place):
                if not is_ours(hold):
                    what = f"card {place}" if place.isdigit() else place
                    return f"{what} is reserved by {hold.label or 'somebody'}"
        return None

    def _fuser(self) -> str | None:
        """0 and pids: used. 1 and not a word: unused. Anything else: it cannot tell."""
        nodes = sorted(str(node) for node in Path("/dev").glob("nvidia*"))
        done = root("fuser", *nodes, ok=None)
        pids = done.stdout.split()
        if done.returncode not in (0, 1) or (done.returncode == 1 and done.stderr):
            return f"cannot tell who uses the GPUs: fuser: {done.stderr.strip()}"
        ours = (f"{MINERS}/", f"/system.slice/{CONTROLLER}")
        for pid in pids:
            group = cgroup_of(int(pid))
            if group and not group.startswith(ours):
                return f"process {pid} uses a GPU"
        return None

    def nightly_near(self, seconds: float) -> str | None:
        """Why something that may take this long cannot begin now. The nightly upgrade
        would find a lock held or a GPU in use, and put itself off."""
        now = datetime.fromtimestamp(time.time(), host_zone())
        due = now.replace(hour=NIGHTLY, minute=0, second=0, microsecond=0)
        if now >= due:
            lock = run_lock(self.host)
            try:  # when the last complete one began and ended
                mark = lock.with_name("last-complete").read_text()
                ended = int(mark.split()[1])
            except (OSError, ValueError, IndexError):
                ended = 0
            over = due.timestamp() < ended <= now.timestamp()
            if not over or not cards.lock_is_free(lock):
                return "today's nightly upgrade has not finished"
            due += timedelta(days=1)
        if now.timestamp() + seconds > due.timestamp() - MARGIN:
            what = f"it can take {seconds / 60:.0f} minutes"
            return f"{what}, and the nightly upgrade comes at {NIGHTLY}:00 AM"
        return None

    # Whether a case may go on

    def look(self) -> None:
        """Ends a case, at the latest after two seconds, if somebody needs a GPU."""
        if time.monotonic() >= self.look_at:
            if who := self.foreign():
                raise Skipped(f"{who}, and tests give way")
            self.look_at = time.monotonic() + 2

    def foreign(self) -> str | None:
        """Who else uses a GPU, or has reserved one, while we use them too."""
        away = self.saved.get("uninstalled") and not (self.p.state / "cards").is_dir()
        if not away and (reserved := self.reserved(self.is_our_hold)):
            return reserved
        if self.is_our_wolf() and somebody_plays():
            return "somebody plays on Wolf"
        # A copy of an upgrade script puts its packages off if it meets our nvidia-smi.
        if self.copy and (self.copy.process.poll() is None or at_work()):
            return None
        for _, pid in self.smi("compute-apps", "gpu_uuid", "pid"):
            if not self.is_ours(int(pid)):
                return f"process {pid} uses a GPU"
        return None

    def is_ours(self, pid: int) -> bool:
        """Whether a miner, a service or somebody else of this run is or has started this
        process. One that ends counts as ours: it has no command line any more."""
        group, folder = cgroup_of(pid), Path(f"/proc/{pid}")
        if not group or group.startswith((f"{MINERS}/", f"/system.slice/{CONTROLLER}")):
            return True
        if self.is_our_unit(group) or self.is_our_container(group):
            return True
        try:
            if not (folder / "cmdline").read_bytes():
                return True
            with contextlib.suppress(PermissionError):  # another user's
                if f"{MARK}=1".encode() in (folder / "environ").read_bytes():
                    return True
            place = f" {gate_place(WORK)} ".encode()
            return place in (folder / "mountinfo").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            return True

    def is_our_wolf(self) -> bool:
        return bool(self.saved.get("wolf")) or "wolf" in self.saved.get("started", {})

    def is_our_container(self, group: str) -> bool:
        """Our Wolf works in containers, by the marks by which it finds its own. Not in
        those of the players: see somebody_plays()."""
        found = re.search(r"/docker-(\w+)\.scope", group)
        if not found or not self.is_our_wolf():
            return False
        shown = '{{.Name}} {{index .Config.Labels "com.docker.compose.project"}}'
        said = run("docker", "inspect", "--format", shown, found[1], ok=None).stdout
        return re.search(r"^/WolfPulseAudio | wolf$", said) is not None

    def is_our_unit(self, group: str) -> bool:
        units = [SERVICES[name].unit for name in self.saved.get("started", {})]
        return any(f"/{x}" in group for x in [*units, *self.saved.get("units", [])])

    def is_scopeless(self, hold: cards.Hold) -> bool:
        """Whether it is the one that the case no-scope makes."""
        name = no_scope_name()
        there = self.saved.get("no_scope") and name.exists()
        return bool(there) and hold.target == name.read_text()

    def is_our_hold(self, hold: cards.Hold) -> bool:
        if hold.kind == "sticky":
            return (
                self.is_our_wolf() if hold.target == "wolf" else self.is_scopeless(hold)
            )
        if hold.kind != "cgroup":
            return False
        if self.is_our_unit(hold.target):
            return True
        try:
            file = self.p.cgroup / hold.target.lstrip("/") / "cgroup.procs"
            pids = file.read_text().split()
        except OSError:
            pids = []
        if not pids:  # its last process has just ended, or is in a folder below
            return not cards.counts(self.p, hold)
        return any(self.is_ours(int(pid)) for pid in pids)

    def refuse_unless_fit(self) -> None:
        if "XDG_RUNTIME_DIR" not in os.environ:
            raise Refused("this is no login session: XDG_RUNTIME_DIR is not set")
        # gpu-yield gives a job a scope of its own only from one of these. Elsewhere the
        # cards would stay reserved until this script itself has ended.
        unit = Path(cgroup_of(os.getpid())).name
        if not re.fullmatch(r"(session|tmux-spawn|vte-spawn|app)-.*\.scope", unit):
            raise Refused(f"run it in a terminal, not in {unit or 'an unknown unit'}")
        ok = LOCAL / "live-ok"
        if not ok.exists() or date.fromtimestamp(ok.stat().st_mtime) != date.today():
            raise Refused(f"nobody attends: touch {ok} on the day of the run")
        if not (self.p.state / "cards").is_dir() or not self.cards:
            raise Refused("wangcoin is not installed")
        if odd := self.odd_cards():
            raise Refused(odd)
        alert = json.loads((ETC / "host.json").read_text())["alert"]
        if not self.alerts and alert != QUIET:
            raise Refused(
                f"`alert` in {ETC}/host.json may reach the owner: use {QUIET}"
            )
        if root("test", "-e", RULE, ok=None).returncode:
            raise Refused(f"{RULE} is missing: without it no miner starts")
        if not (OPT / f"profiles/{self.profile}/argv").exists():
            raise Refused(f"profile {self.profile} is not installed")
        if why := self.strangers():
            raise Refused(why)

    def accept_profile(self) -> None:
        """A real miner may run only where the market job has just let it."""
        if not self.real:
            return
        file = self.money / "decision.json"
        last = read_decision(file, time.time(), False)
        if not last.valid or last.profile != self.profile:
            raise Refused(f"the market job does not let {self.profile} mine now")
        self.allowed = None if last.cards is None else set(last.cards)
        self.limit = json.loads(file.read_text())["until"]

    # Live-test mode

    def save(self, **changes) -> None:
        """Notes what is about to be changed, for a cleanup by whichever run."""
        self.saved |= changes
        write(saved_file(), json.dumps(self.saved) + "\n")

    def begin(self) -> None:
        def text(name):
            file = self.money / name
            return [file.read_text(), file.stat().st_mtime] if file.exists() else None

        def says(verb, unit):
            return run("systemctl", verb, unit, ok=None).returncode == 0

        self.save(
            profile=self.profile,
            enabled=(self.p.state / "enabled").exists(),
            active=[x for x in (CONTROLLER, TIMER) if says("is-active", x)],
            at_boot=[x for x in (CONTROLLER, TIMER) if says("is-enabled", x)],
        )
        self.stop_market()  # else it could write once more after this look at its files
        self.save(files={name: text(name) for name in FILES})
        self.accept_profile()  # once more: it may have decided since
        self.arm()

    def stop_market(self) -> None:
        root("touch", self.p.state / "live-test")
        root("systemctl", "stop", MARKET)

    def arm(self, idle: int = IDLE) -> None:
        """The market job waits, only this script decides, and `idle` unused seconds are
        enough for a miner."""
        self.stop_market()
        address = self.saved.get("address") or own_address()
        self.save(address=address)
        write_root(self.money / "own-addresses", f"{address}\n", "wangcoin-money")
        self.wish = {}
        self.decide()
        file = UNITS / f"{CONTROLLER}.d/live-test.conf"
        if idle == IDLE:
            root("mkdir", "-p", file.parent)
            write_root(file, f"[Service]\nEnvironment=WANGCOIN_TEST_IDLE_S={idle}\n")
        else:
            root("rm", "-f", file)
        root("systemctl", "daemon-reload")
        self.idle = idle
        self.restart_controller()

    def restart_controller(self) -> None:
        self.expect_start()
        root("systemctl", "stop", CONTROLLER, seconds=120)
        begin = time.time()
        root("systemctl", "start", CONTROLLER)
        wait_until(lambda: self.status(begin), 30, "the controller's first report")

    def expect_start(self) -> None:
        """Else the controller alerts at its third start in a day."""
        root("touch", self.p.state / "enabled")

    def decide(self, **changes) -> None:
        nothing = {"profile": None, "cards": None, "tests": {}, "restart": {}}
        self.wish = nothing | self.wish | changes
        until = time.time() + AHEAD
        if self.limit:
            until = min(until, self.limit)
        content = {**self.wish, "until": until, "why": "live test"}
        text = json.dumps(content) + "\n"
        write_root(self.money / "decision.json", text, "wangcoin-money")

    # What the host says

    def status(self, since: float | None = None) -> dict:
        """The controller's last report by card; {} if it is old."""
        file = self.p.state / "state/status.json"
        try:
            content = json.loads(file.read_text())
        except (FileNotFoundError, ValueError):
            return {}
        fresh = content["time"] > (since or time.time() - 15)
        return content["cards"] if fresh else {}

    def card(self, n: int) -> dict:
        return self.status().get(str(n), {})

    def busy(self, n: int) -> bool:
        """Whether a miner is there, or nobody can tell."""
        unit = f"{MINERS}/{cards.miner_unit(n)}"
        return cards.populated(self.p, unit) is not False

    def pids(self, n: int) -> set[int]:
        return set(running(self.p.cgroup, n))

    def mined_on(self) -> list[int]:
        """The cards on which a miner runs."""
        return [n for n in self.cards if self.pids(n)]

    def smi(self, what: str, *fields: str) -> list[list[str]]:
        options = (
            f"--query-{what}={','.join(fields)}",
            "--format=csv,noheader,nounits",
        )
        rows = run("nvidia-smi", *options).stdout.splitlines()
        return [[x.strip() for x in row.split(",")] for row in rows]

    def memory(self) -> dict[int, tuple[int, int]]:
        """Card -> MiB in use and in all."""
        rows = {u: rest for u, *rest in self.smi("gpu", "uuid", *MEMORY)}
        return {n: tuple(map(int, rows[uuid])) for n, uuid in self.cards.items()}

    def on_gpu(self, n: int) -> set[int]:
        rows = self.smi("compute-apps", "gpu_uuid", "pid")
        return {int(pid) for uuid, pid in rows if uuid == self.cards[n]}

    def journal(self, since: float, *match: str, form: str = "cat") -> str:
        # The miners' journal and, as the + says, the host's, where systemd writes.
        where = ("--namespace=+wangcoin", f"--since=@{since:.6f}", "-q", "-o", form)
        return root("journalctl", *where, *match, ok=(0, 1)).stdout

    def refusals(self, since: float) -> None:
        said = self.journal(since, "-t", "gpu-yield").splitlines()
        if refused := [line for line in said if line.startswith("refused")]:
            raise Failed(f"gpu-yield {refused[0]}")

    def why_no_sample(self) -> str:
        """Tries to sample the GPUs as the controller does; "" if it could."""
        program = OPT / "lib/wangcoin/sampler.py"
        said = run("/usr/bin/python3", "-I", "-B", program, ok=(0, 3)).stdout
        return json.loads(said).get("why", "")

    def counting(self, place) -> list[cards.Hold]:
        return [h for h in cards.holds(self.p, str(place)) if cards.counts(self.p, h)]

    # What the cases do

    def next_number(self) -> int:
        self.number += 1
        return self.number

    def mine(self, *minors: int) -> dict[int, set[int]]:
        """Has these cards mined, all without any. Returns once each miner has filled its
        card, with their pids. The first time, the memory test comes before."""
        minors = minors or tuple(self.cards)
        if self.real:
            if self.allowed is not None and not self.allowed.issuperset(minors):
                raise Skipped(f"{self.profile} may only use card {min(self.allowed)}")
            if not self.mined:
                self.limit = min(self.limit, time.time() + REAL_LIMIT)
                self.mined = True
            if self.limit - time.time() < 60:
                raise Failed(f"{self.profile} may not be mined any longer in this run")
        self.decide(profile=self.profile, cards=sorted(minors), tests={})
        begin = time.monotonic()
        for n in minors:

            def mines(n=n):
                card = self.card(n)
                doing, why = card.get("doing"), card.get("why", "")
                if doing == "out":
                    raise Failed(f"card {n} is out: {why}")
                waits = time.monotonic() - begin - self.idle
                if waits > 120 and not why.startswith("tests whether GPU memory"):
                    raise Failed(f"card {n} is not mined on: {why}")
                return doing == "mining" and self.pids(n)

            what = f"the memory test on card {n} tests whether GPU memory is cleared"
            wait_until(mines, 900 + self.idle, what)
        wait_until(lambda: self._full(minors), 180, "the miners fill their cards")
        return {n: self.pids(n) for n in minors}

    def _full(self, minors) -> bool:
        """The fake miner takes all there is; a real one is ready when it takes no more."""
        now = self.memory()
        if not self.real:
            return all(now[n][0] >= 0.95 * now[n][1] for n in minors)
        time.sleep(5)
        then = self.memory()
        return all(then[n][0] == now[n][0] > 1000 for n in minors)

    def gone(self, minors, seconds: float) -> float:
        """Waits until no miner is on these cards. Returns how long that took."""
        begin = time.monotonic()
        what = f"no miner on {', '.join(map(str, minors))}"
        wait_until(lambda: not any(map(self.busy, minors)), seconds, what)
        return time.monotonic() - begin

    def probe(self, wanted: dict[int, str], seconds=90) -> dict[int, tuple[int, str]]:
        """Runs our test program in the miners' place, one per card, through the
        controller. Returns exit status and output."""
        since = time.time()
        tests = {str(n): {"id": self.next_number(), "args": wanted[n]} for n in wanted}
        self.decide(profile=None, tests=tests)

        def ended():
            found = {n: self.card(n).get("test", {}) for n in wanted}
            good = all(found[n].get("id") == tests[str(n)]["id"] for n in wanted)
            return good and {n: test["exit"] for n, test in found.items()}

        exits = wait_until(ended, seconds, "the probes' results")
        # A status of 0 is only concluded by the controller: so there has to be output.
        said = {
            n: wait_until(lambda n=n: self.said(n, since), 5, "output") for n in exits
        }
        return {n: (exits[n], said[n]) for n in exits}

    def said(self, n: int, since: float) -> str:
        return self.journal(since, f"_SYSTEMD_UNIT={cards.miner_unit(n)}")

    def job(self, *command, card: int | None = None, before=(), env=None) -> Job:
        """A GPU job, started as everybody starts one."""
        env = dict(env or {})
        if card is not None:
            env["CUDA_VISIBLE_DEVICES"] = self.cards[card]
        return Job(*before, self.gpu_job, *command, env=env)

    def alone(self, minors, worker: int, seconds: float, also=lambda: None) -> bool:
        """Watches a worker until its end: no miner may be on these cards. Returns whether
        it was seen on a GPU."""
        end, seen, looks = time.monotonic() + seconds, False, 0
        while alive(worker):
            for n in minors:
                if self.pids(n) and alive(worker):
                    raise Failed(f"card {n}: a miner runs beside the job")
            if looks % 10 == 0:
                seen = seen or any(worker in self.on_gpu(n) for n in minors)
                also()
            looks += 1
            look()
            if time.monotonic() > end:
                raise Failed(f"the worker has not ended within {seconds} s")
            time.sleep(0.2)
        return seen

    def late_start(self, n: int) -> int:
        """Starts the installed miner service as if its start had been waiting for long:
        not bound to the controller, and with a permit of its own that can only run
        `gputest cat /`. Returns its exit status."""
        text = miner_unit_text()
        permit = write(WORK / "permit", "test cat /\n")
        for old, new in (
            (r"^ConditionPathExists=.*\n", ""),
            (r"^BindsTo=wangcoin\.service ", "BindsTo="),
            (r"^After=wangcoin\.service ", "After="),
            (r"/run/wangcoin/permit/%i:/permit", f"{permit}:/permit"),
            (r"^Type=exec$", "Type=oneshot"),
        ):
            text, found = re.subn(old, lambda _, new=new: new, text, flags=re.M)
            if not found:
                raise Failed(f"the miner unit has changed: no {old}")
        self.add_unit(LATE_START.format(""), text)
        # 75: the lock is held. A last child of a killed launcher, such as whisper-job's
        # `sleep 0.2`, has it for a moment longer; what counts is what comes after that.
        end = time.monotonic() + 3
        while (code := self._late_start(n)) == 75 and time.monotonic() < end:
            time.sleep(0.2)
        return code

    def _late_start(self, n: int) -> int:
        unit = LATE_START.format(n)
        if root("systemctl", "start", unit, ok=None).returncode == 0:
            return 0
        ask = ("-p", "ExecMainCode", "-p", "ExecMainStatus")
        shown = run("systemctl", "show", *ask, unit).stdout.splitlines()
        found = dict(line.split("=", 1) for line in shown)
        root("systemctl", "reset-failed", unit, ok=None)
        if found["ExecMainCode"] == "0":  # it never ran, for whatever reason
            raise Failed(f"a late start on card {n} could not be tried")
        return int(found["ExecMainStatus"])

    # Putting things back. Every step looks for itself whether there is something to
    # undo, so it does not matter where a run was interrupted.

    def cleanup(self, final: bool = False) -> bool:
        """Undoes what the last case did, and at the end what begin() did. A step that
        fails does not keep the others from being done, but mining and the market job
        stay off until all is as it was. Returns whether it is."""
        global WATCH
        watch, WATCH = WATCH, None
        try:
            return self._cleanup(final)
        finally:
            WATCH = watch

    def _cleanup(self, final: bool) -> bool:
        steps = [
            self.settle,
            self.thaw,
            self.kill_ours,
            self.stop_services,
            self.free_wolf,
            self.remove_units,
            self.install_again,
            self.restore_state,
            self.stop_mining,
            self.restore_record,
        ]
        if final and self.saved:
            steps.append(self.restore_files)
        steps.append(
            self.restore_settings
        )  # now that no probe can change them any more
        good = all([self._undo(step) for step in steps])
        if final and good and self.saved:
            good = self._undo(self.restore_units) and self._undo(self.leave_live_test)
        if final and good:
            saved_file().unlink(missing_ok=True)
            self.saved = {}
        elif final:
            say("not everything is undone, so nothing is mined: run `undo` later")
        return good

    def _undo(self, step) -> bool:
        try:
            step()
        except Exception as error:
            say(f"CLEANUP {step.__name__}: {type(error).__name__}: {error}")
            return False
        return True

    def settle(self) -> None:
        """Waits for root commands of a run that was killed: they go on without it."""
        mark = "\0".join(("", *SUDO[1:], "")).encode()

        def left():
            for file in Path("/proc").glob("[0-9]*/cmdline"):
                with contextlib.suppress(OSError):
                    if mark in file.read_bytes():
                        return True
            return False

        wait_until(lambda: not left(), 400, "the commands of an earlier run end")

    def thaw(self) -> None:
        frozen = WORK / "frozen"
        if os.path.ismount(frozen):
            root("fsfreeze", "-u", frozen, ok=None)  # an error if it is not frozen
            self.kill_ours()
            root("umount", frozen)

    def kill_ours(self) -> None:
        """Everything started here, wherever it is by now: our processes have a mark in
        their environment; root's run a command of this file, or are a copy of an upgrade
        script and what it has started, which _reap finds."""
        me, work = re.escape(str(ME)), re.escape(str(WORK))
        roots = rf"{me} _|{work}/package-program( |$)"

        def ours() -> list[Path]:
            found = []
            for folder in Path("/proc").glob("[0-9]*"):
                with contextlib.suppress(OSError):
                    marked = f"{MARK}=1".encode() in (folder / "environ").read_bytes()
                    if marked and alive(int(folder.name)):
                        found.append(folder)
            return found

        def is_subtitles(folder: Path) -> bool:
            with contextlib.suppress(OSError):
                return b"/whisper-job\0" in (folder / "cmdline").read_bytes()
            return False

        # The real one removes its scratch folder if it is asked to end.
        for folder in filter(is_subtitles, ours()):
            kill(int(folder.name), signal.SIGTERM)
            with contextlib.suppress(Failed):
                wait_until(lambda x=folder: not alive(int(x.name)), 5, "it ends")

        def none_left() -> bool:
            for folder in (found := ours()):
                kill(int(folder.name))
            reap = ("/usr/bin/python3", "-I", ME, "_reap", WORK)
            kills = (("pkill", "-KILL", "-f", roots), reap)
            ends = [root(*words, ok=(0, 1)).returncode for words in kills]
            return not found and 0 not in ends

        wait_until(none_left, 20, "our own processes end")

    def tidy(self) -> None:
        """cleanup() in the middle of a case."""
        if not self.cleanup():
            raise Failed("what it had done so far could not be undone")

    def refuse_beside_others(self) -> None:
        """Since a run was killed, somebody may have begun to work."""
        if self.earlier and (who := self.foreign()):
            raise Failed(f"{who}, so no service is touched: run `undo` later")

    def stop_services(self) -> None:
        """Those we have started, as long as that start is provably ours: somebody, or an
        upgrade, may have started one again since."""
        started = self.saved.get("started", {})
        if started:
            self.refuse_beside_others()
        for name, was in started.items():
            service = SERVICES[name]
            wait_until(
                lambda x=service: not x.is_queued(), 60, "systemd is done with it"
            )
            if service.stopped():
                if name == "llm" and not cards.lock_is_free(run_lock(self.host)):
                    why = "an upgrade runs, which may start the LLM again"
                    raise Failed(f"{why}: look after it, and `{service.stop_word}`")
                if name != "wolf" and service.state() == "failed":
                    say(f"{service.unit} has failed: see its journal")
                continue
            here = was["boot"] == self.p.boot_id
            if not (here and was["id"] and was["id"] == service.invocation()):
                why = "is on, and that is not provably our start"
            elif self.earlier and name == "comfy-edit":
                why = "is on since a run that was killed, and may hold somebody's work"
            elif name == "wolf" and somebody_plays():
                why = "is on, and somebody plays"
            else:
                service.stop()
                continue
            raise Failed(f"{service.unit} {why}: see to it, then `{service.stop_word}`")
        if started:
            self.save(started={})

    def break_wolf(self) -> None:
        """Has Wolf's own cleanup fail."""
        self.save(wolf=self.saved.get("wolf") or True)
        write(wolf_drop_in(), "[Service]\nExecStopPost=\nExecStopPost=/bin/false\n")
        run("systemctl", "--user", "daemon-reload")

    def free_wolf(self) -> None:
        if self.saved.get("wolf"):
            wolf_drop_in().unlink(missing_ok=True)
            run("systemctl", "--user", "daemon-reload")
            self.refuse_beside_others()
            if self.earlier and not self.left_by_our_wolf():
                self.save(wolf=False)
                return
            if somebody_plays() or not SERVICES["wolf"].stopped():
                raise Failed("Wolf is on, or somebody plays: later, `stream-stop`")
            wolf_down()
            run("systemctl", "--user", "reset-failed", "wolf.service", ok=None)
            if SERVICES["wolf"].state() == "failed":
                raise Failed("wolf.service still counts as failed")
            for n in self.cards:
                if any(hold.target == "wolf" for hold in self.counting(n)):
                    raise Failed(f"card {n} is still reserved after Wolf's cleanup")
            with contextlib.suppress(OSError):  # not empty: somebody's
                wolf_drop_in().parent.rmdir()
            self.save(wolf=False)

    def left_by_our_wolf(self) -> bool:
        """After a killed run. What another Wolf has left is its users' affair."""
        reserved = any(h.target == "wolf" for n in self.cards for h in self.counting(n))
        last = SERVICES["wolf"].invocation()
        if last in ("", self.saved["wolf"]):
            return True
        if reserved:
            raise Failed("Wolf has run again since: see to it, then `stream-stop`")
        return False

    def add_unit(self, name: str, text: str) -> None:
        self.save(units=sorted({*self.saved.get("units", []), name}))
        write_root(UNITS / name, text)
        root("systemctl", "daemon-reload")

    def remove_units(self) -> None:
        for name in self.saved.get("units", []):
            root("systemctl", "stop", name.replace("@.", "@*."), ok=(0, 5))
            root("rm", "-f", UNITS / name)
        if self.saved.get("units"):
            root("systemctl", "daemon-reload")
            self.save(units=[])

    def install_again(self) -> None:
        if self.saved.get("uninstalled"):
            unfinished = (self.p.state / "untried").exists()
            if unfinished or not (self.p.state / "cards").is_dir():
                installer("install")
            self.find_cards()
            self.arm()
            self.save(uninstalled=False)

    def note_settings(self) -> None:
        """Before a probe that tries to change them."""
        self.save(settings=self.smi("gpu", *SETTINGS))

    def restore_settings(self) -> None:
        """NVML does not tell whether clocks are locked; the probe itself undoes that."""
        if before := self.saved.get("settings"):
            if any(map(self.busy, self.cards)):
                raise Failed("a miner or probe still runs, and may change them again")
            now = {uuid: rest for uuid, *rest in self.smi("gpu", *SETTINGS)}
            for uuid, *old in before:
                if now[uuid] == old:
                    continue
                if self.earlier or self.strangers():  # maybe somebody has set that
                    say(f"look at {uuid}: {now[uuid]}, but {old} before the tests")
                    continue
                if now[uuid][0] != old[0]:
                    mode = int(old[0] == "Enabled")
                    root("nvidia-smi", "-i", uuid, "-pm", mode)
                if now[uuid][1] != old[1]:
                    root("nvidia-smi", "-i", uuid, "-pl", old[1])
            self.save(settings=None)

    def make_record_old(self, n: int) -> str:
        """Has a card's memory test due again, as after a new driver."""
        file = self.p.state / f"state/residue/{n}"
        old = f"{self.cards[n]} 0.0 clean\n"
        self.save(record=[n, file.read_text(), old])
        write(file, old)
        return old

    def restore_state(self) -> None:
        if self.saved.get("no_scope"):
            for n in self.lock_files():  # also one that the driver does not name now
                for hold in filter(self.is_scopeless, self.counting(n)):
                    run(self.gpu_yield, "--release", hold.target)
                if any(map(self.is_scopeless, self.counting(n))):
                    raise Failed(f"card {n} is still reserved by the case no-scope")
            self.save(no_scope=False)

    def restore_record(self) -> None:
        """Once no memory test runs any more, and the controller has noted its result."""
        if record := self.saved.get("record"):
            if any(map(self.busy, self.cards)):
                raise Failed("a memory test or miner still runs")
            self.next_look()
            n, good, old = record
            file = self.p.state / f"state/residue/{n}"
            if file.read_text() == old:  # else there is a new verdict, which counts
                write(file, good)
            self.save(record=None)

    def stop_mining(self) -> None:
        # Not before begin() has saved what decide() replaces.
        if (self.p.state / "live-test").exists() and self.saved.get("files"):
            self.decide(profile=None, tests={})
            self.next_look()  # until then it may still start what was decided before
            self.gone(self.cards, 60)
            self.stop_networks()

    def next_look(self) -> None:
        """The controller has read the last decision, or is off, and its miners with it."""
        if run("systemctl", "is-active", CONTROLLER, ok=None).returncode:
            root("systemctl", "stop", CONTROLLER, seconds=120)
            return
        later = time.time() + 4  # it looks every three seconds
        wait_until(lambda: self.status(later), 30, "the controller's next look")

    def stop_networks(self) -> None:
        """One that is stuck would keep its card from being mined on for good."""
        networks = (f"wangcoin-net@{n}.service" for n in self.cards)
        root("systemctl", "stop", *networks, ok=(0, 5))

    def restore_files(self) -> None:
        root("systemctl", "stop", CONTROLLER, seconds=120)
        self.gone(self.cards, 60)
        self.stop_networks()
        for name, old in self.saved.get("files", {}).items():
            if old is None:
                root("rm", "-f", self.money / name)
            else:
                write_root(self.money / name, old[0], "wangcoin-money")
                root("touch", "-d", f"@{old[1]}", self.money / name)
        drop_in = UNITS / f"{CONTROLLER}.d"
        root("rm", "-f", drop_in / "live-test.conf")
        if drop_in.is_dir() and not any(drop_in.iterdir()):
            root("rmdir", drop_in)
        root("systemctl", "daemon-reload")

    def restore_units(self) -> None:
        if self.saved["enabled"] or CONTROLLER in self.saved["active"]:
            root("touch", self.p.state / "enabled")  # see leave_live_test()
        for unit in (TIMER, CONTROLLER):
            at_boot = run("systemctl", "is-enabled", unit, ok=None).returncode == 0
            if at_boot != (unit in self.saved["at_boot"]):
                root("systemctl", "disable" if at_boot else "enable", unit)
        for unit in (TIMER, CONTROLLER):  # the one that starts miners last
            running = unit in self.saved["active"]
            root("systemctl", "start" if running else "stop", unit)

    def leave_live_test(self) -> None:
        """Last of all: the market job may run again."""
        self.save(files={})  # what it writes from now on must not be undone
        leave = ("rm", "-f", self.p.state / "live-test")
        if self.saved["profile"] != "fake":
            # At once: a first payout may have come meanwhile. It needs `enabled`.
            root(*leave)
            start = ("systemctl", "start", MARKET)
            if root(*start, seconds=270, ok=None).returncode:
                say(f"look at {MARKET}: it has failed")
        if not self.saved["enabled"]:
            root("rm", "-f", self.p.state / "enabled")
        root(*leave)


MEMORY = ("memory.used", "memory.total")
SETTINGS = ("uuid", "persistence_mode", "power.limit")
FILES = ("decision.json", "own-addresses", "leftovers.json")  # in money/


# --- the cases


class Case(NamedTuple):
    test: object
    about: str
    longest: int  # minutes; then it is stopped
    idle: int = IDLE
    real: bool = False  # whether it makes sense with a real miner
    alerts: bool = False  # whether gpu-yield sends an alert to the owner in it
    agreed: bool = False  # whether somebody has to agree: see above


CASES: dict[str, Case] = {}


def case(name: str, about: str, longest: int, **more):
    def add(test):
        CASES[name] = Case(test, about, longest, **more)
        return test

    return add


def used_card(live: Live, job: Job, n: int) -> None:
    if not job.find(f"gputest: 1 visible, using {live.cards[n]}"):
        raise Failed(f"card {n}: its job has used another one")


def within(times: list[float], median: float, worst: float) -> str:
    """Judges times in seconds."""
    middle, most = statistics.median(times), max(times)
    said = f"median {middle:.1f} s, worst {most:.1f} s, {len(times)} times"
    if middle > median or most > worst:
        raise Failed(f"{said}; allowed: median {median} s, worst {worst} s")
    return said


def listening_name() -> tuple[str, str, int]:
    """The fake profile's endpoint: its name, its address in the sandbox, its port."""
    host, port = (OPT / "endpoints/fake").read_text().split()
    lines = map(str.split, (OPT / "etc/hosts").read_text().splitlines())
    return host, next(address for address, name in lines if name == host), int(port)


def through_forwarder(n: int) -> tuple[str, str]:
    """Fetches something from the fake profile's endpoint, from within the network of a
    card's miner. That systemd's socket accepts a connection would prove nothing. Returns
    the kernel's number for this network, which it gives only once, and the address the
    forwarder has taken."""
    host, inside, port = listening_name()
    ask = ("systemctl", "show", "--value", f"wangcoin-net@{n}.service", "-p")
    pid = run(*ask, "MainPID").stdout.strip()
    me = (f"--setuid={os.getuid()}", f"--setgid={os.getgid()}")
    client = ("/usr/bin/python3", "-I", ME, "_tls", inside, port, host)
    said = root("nsenter", f"--net=/proc/{pid}/ns/net", *me, *client).stdout
    used = Path(f"/run/wangcoin-fwd/fake-{n}").read_text().strip()
    ask_proxy = ("systemctl", "show", "--value", "-p", "MainPID")
    proxy = run(*ask_proxy, f"wangcoin-fwd-fake@{n}.service").stdout.strip()
    goes_to = Path(f"/proc/{proxy}/cmdline").read_text().split("\0")[-2]
    if goes_to.rpartition(":")[0] != used:
        raise Failed(f"card {n}: its forwarder goes to {goes_to}, not to {used}")
    return said.split()[0], used


def in_its_network(n: int, miner: int) -> bool:
    """Whether a miner is in the network that its card has now, and that is not ours."""
    ask = ("systemctl", "show", "--value", "-p", "MainPID", f"wangcoin-net@{n}.service")
    pids = (miner, run(*ask).stdout.strip(), "self")
    places = [f"/proc/{pid}/ns/net" for pid in pids]
    its, cards_, ours = root("stat", "-L", "-c", "%i", *places).stdout.split()
    return its == cards_ != ours


def brief(said: str) -> str:
    """What matters in the output of a probe that did not pass."""
    lines = said.strip().splitlines()
    marks = r"REACHED|ACCEPTED|unclear|not tried|^own "
    return "; ".join([x for x in lines if re.search(marks, x)] or lines[-1:])


@case(
    "sandbox", "a miner reaches no file, address, device or namespace of the host", 30
)
def sandbox(live: Live) -> str:
    host, inside, port = listening_name()
    ssh = re.search(r"^port (\d+)", root("/usr/sbin/sshd", "-T").stdout, re.M)[1]
    route = json.loads(run("ip", "-4", "-j", "route", "show", "default").stdout)
    with socket.create_server(("127.0.0.1", 0)) as ours:
        own = ours.getsockname()[1]
        # The same probes have to succeed on the host, or their failing says nothing.
        # In a namespace of its own there is no way out (4), and nobody listens (1).
        reachable = {"1.1.1.1 443": 4, f"127.0.0.1 {ssh}": 1, f"127.0.0.1 {own}": 1}
        for target in reachable:
            run(live.gputest, "net", *target.split())
        # These may be switched off at the moment: the gateway's web page, the LLM and
        # Open WebUI.
        others = {f"{route[0]['gateway']} 80": 4}
        others |= {"127.0.0.1 11434": 1, "127.0.0.1 3000": 1}
        checks = {f"net {to}": code for to, code in (reachable | others).items()}
        checks[f"net {host} {port}"] = 0  # the one way out; see through_forwarder()
        paths = ["/home", "/mnt", "/run", "/var", "/run/docker.sock"]
        for path in [*paths, str(live.p.state / "money"), "/etc/passwd"]:
            if not os.path.exists(path):
                raise Failed(f"{path} does not exist on the host either")
            checks[f"cat {path}"] = 1
        found = live.figures["probes"] = {}
        for args, right in checks.items():
            found[args] = live.probe(dict.fromkeys(live.cards, args))
            for n, (code, said) in found[args].items():
                if code != right:
                    what = f"card {n}: `{args}` ended with {code}, not {right}"
                    raise Failed(f"{what}: {brief(said)}")
    live.note_settings()
    for name in ("hostile {}", "tamper"):
        for n, (code, said) in live.probe(
            {n: name.format(n) for n in live.cards}, 120
        ).items():
            live.figures[f"{name.split()[0]} on card {n}"] = said
            if code:
                raise Failed(f"`{name.format(n)}` ended with {code}: {brief(said)}")

    since = time.time()
    miners = live.mine()
    for n, uuid in live.cards.items():
        if f"gputest: 1 visible, using {uuid}" not in live.said(n, since):
            raise Failed(f"card {n}: its miner does not see exactly its own GPU")
    spaces = {}
    for kind in ("net", "ipc"):
        places = {n: f"/proc/{min(miners[n])}/ns/{kind}" for n in miners}
        spaces[kind] = {n: root("readlink", x).stdout for n, x in places.items()}
        spaces[kind]["host"] = os.readlink(f"/proc/self/ns/{kind}") + "\n"
        if len(set(spaces[kind].values())) != len(miners) + 1:
            raise Failed(f"a shared {kind} namespace: {spaces[kind]}")
    live.figures["namespaces"] = spaces
    for n in live.cards:
        through_forwarder(n)
    from_outside = run(live.gputest, "net", inside, port, ok=None).returncode
    if from_outside == 0:
        raise Failed("the forwarded port can be reached from the host's side")
    return f"{len(checks)} probes, {len(miners)} miners"


@case("hostile-pair", "two hostile miners at once cannot reach each other", 15)
def hostile_pair(live: Live) -> str:
    if len(live.cards) < 2:
        raise Skipped("there is only one card")
    pair = list(live.cards)[:2]
    since = time.time()
    found = live.probe({n: f"hostile {n}" for n in pair}, 120)
    live.figures["output"] = {n: said for n, (_, said) in found.items()}
    for n, (code, said) in found.items():
        if code:
            raise Failed(f"card {n}: exit {code}: {brief(said)}")
    # It says everything at its end, and systemd tells when it was started.
    begun, ended = [], []
    for n in pair:
        unit = cards.miner_unit(n)
        started = live.journal(since, f"UNIT={unit}", "JOB_TYPE=start", form="json")
        said = live.journal(since, f"_SYSTEMD_UNIT={unit}", form="json")
        begun.append(stamps(started)[-1])
        ended.append(stamps(said)[-1])
    both = min(ended) - max(begun)
    if both < 20:
        raise Failed(f"they ran together for {both:.0f} s only")
    return f"together for {both:.0f} s"


def stamps(entries: str, field: str = "__REALTIME_TIMESTAMP") -> list[float]:
    """The times of journal entries in seconds."""
    return [int(json.loads(line)[field]) / 1e6 for line in entries.splitlines()]


@case("clocks", "a miner cannot change clocks, power limit or persistence", 15)
def clocks(live: Live) -> str:
    kinds = ("clocks.applications", "clocks.max")
    fields = [f"{kind}.{part}" for kind in kinds for part in ("graphics", "memory")]
    fields = ["uuid", "persistence_mode", "power.limit", *fields]
    before = live.smi("gpu", *fields)
    live.note_settings()
    found = live.probe({n: "tamper" for n in live.cards})
    live.figures |= {"before": before, "tamper": found}
    after = live.smi("gpu", *fields)
    if after != before:
        raise Failed(f"changed from {before} to {after}")
    if bad := [n for n, (code, _) in found.items() if code]:
        raise Failed(f"card {bad[0]}: {brief(found[bad[0]][1])}")
    return "unchanged"


def evict(live: Live, minors: list[int]) -> str:
    times = []
    for count in range(ROUNDS):
        # A real miner needs longer to fill its card, and has 30 minutes in all.
        if live.real and count >= 10 and live.limit - time.time() < 180:
            break
        miners = live.mine(*minors)
        jobs = [live.job(live.gputest, "alloc", ALLOC, card=n) for n in minors]
        each = [job.until("ms=", 60)[0] for job in jobs]
        for n, job in zip(minors, jobs, strict=True):
            used_card(live, job, n)
        # A real miner may leave that much free: then the time alone would say nothing.
        if left := [n for n in minors if any(map(alive, miners[n]))]:
            raise Failed(f"card {left[0]}: the job runs beside the miner")
        times.append(max(each))
        live.figures.setdefault("seconds", []).append(each)
        for job in jobs:
            job.good(60)
    return within(times, 2, 5)


@case("evict-1", f"a job has {ALLOC} GiB of a full card within seconds", 45, real=True)
def evict_1(live: Live) -> str:
    return evict(live, [min(live.allowed or live.cards)])


@case("evict-4", "the same on every card at once", 45, real=True)
def evict_4(live: Live) -> str:
    return evict(live, list(live.cards))


@case(
    "gpu-job", "it frees the right cards, and keeps a job's memory limit", 30, real=True
)
def gpu_job(live: Live) -> str:
    card, *others = live.cards
    limit = 40 << 30
    show = 'cat "/sys/fs/cgroup$(sed s/0::// /proc/self/cgroup)/memory.max"; exec "$@"'
    scope = ("systemd-run", "--user", "--scope", "--quiet", f"-pMemoryMax={limit}")
    ways = {
        "one card": {"card": card},
        "one card, not waiting": {"card": card, "env": {"GPU_JOB_NOWAIT": "1"}},
        "no card named": {},
        "in a scope with a limit": {"card": card, "before": scope},
    }
    for way, how in ways.items():
        before = live.mine()
        alloc = (live.gputest, "alloc", 1, "--hold", 10)
        job = live.job("sh", "-c", show, "sh", *alloc, **how)
        job.until("ms=", 60)
        if "card" in how:
            used_card(live, job, card)
        beside = live.mined_on()
        if beside != (others if "card" in how else []):
            raise Failed(f"{way}: then there were miners on {beside}")
        if any(live.pids(n) != before[n] for n in beside):
            raise Failed(f"{way}: another card's miner did not go on")
        if "before" in how and str(limit) not in [line for _, line in job.lines]:
            raise Failed(f"{way}: the memory limit is {job.lines[0][1]}")
        while job.process.poll() is None:
            back = [n for n in live.mined_on() if n not in beside]
            if back and job.process.poll() is None:
                raise Failed(f"{way}: a miner came back to card {back[0]} too early")
            look()
            time.sleep(0.2)
        job.good(60)
        if any(live.pids(n) != before[n] for n in beside):
            raise Failed(f"{way}: another card's miner did not go on until the end")
    return ", ".join(ways)


HOLD_ALL = r"""
. "$1"; gputest=$2; shift 2
now() { echo "${EPOCHREALTIME/[.,]/}"; }
begin=$(now)
gpu_yield_hold all --wait 10 || exit 76
echo "hold=$(( $(now) - begin ))"
for uuid; do CUDA_VISIBLE_DEVICES=$uuid "$gputest" alloc 22 & done
wait
"""


@case("whisper", "a subtitle job has all cards within its two seconds", 60, real=True)
def whisper(live: Live) -> str:
    helper = live.gpu_yield.parents[1] / "lib/gpu-yield.sh"
    holds, times = [], []
    for count in range(ROUNDS):
        if live.real and count >= 10 and live.limit - time.time() < 300:
            break
        miners = live.mine()
        job = Job(
            "bash", "-c", HOLD_ALL, "sh", helper, live.gputest, *live.cards.values()
        )
        holds.append(int(job.until("hold=", 60)[1]) / 1e6)
        if left := [n for n, pids in miners.items() if any(map(alive, pids))]:
            raise Failed(f"card {left[0]}: its miner was there after the hold")
        job.good(60)
        found = [at for at, line in job.lines if line.startswith("ms=")]
        if len(found) != len(live.cards):
            raise Failed(f"{ALLOC} GiB on {len(found)} cards only")
        times.append(max(found))
        live.figures |= {"hold": holds, "seconds": times}
    said = f"hold: worst {max(holds):.2f} s; {ALLOC} GiB: {within(times, 2, 5)}"
    if max(holds) > 1.5:  # else the real one could be refused, which alerts the owner
        raise Failed(f"{said}; whisper-job allows only 2 s")

    before = live.mine()
    speech = WORK / "speech.wav"
    words = "flite=text='This is a short test of the subtitles on this machine.'"
    options = ("-v", "error", "-y", "-f", "lavfi", "-i", words, "-ar", "16000")
    run("ffmpeg", *options, speech)
    env = {"SSH_ORIGINAL_COMMAND": "lang=en wait=0"}
    with speech.open("rb") as file, (WORK / "whisper.err").open("w+") as err:
        program = live.gpu_yield.with_name("whisper-job")
        job = Job(program, env=env, stdin=file, stderr=err)
        code = job.end(600)
        why = Path(err.name).read_text().strip()
    text = "\n".join(line for _, line in job.lines)
    live.figures["srt"] = text
    if code or not re.match(r"1\n\d\d:\d\d:\d\d,\d{3} --> .+\n.*\w", text):
        raise Failed(f"whisper-job ended with {code}, {len(text)} characters: {why}")
    if left := [n for n, pids in before.items() if any(map(alive, pids))]:
        raise Failed(f"the miner on card {left[0]} was not stopped")
    return f"{said}; the 2 s of whisper-job are enough"


class Service(NamedTuple):
    """Somebody else's service, started and stopped by the commands people use."""

    unit: str
    start_word: str
    stop_word: str
    seconds: int
    manager: tuple = ("--user",)

    def state(self) -> str:
        ask = ("show", "-p", "ActiveState", "--value", self.unit)
        return run("systemctl", *self.manager, *ask).stdout.strip()

    def stopped(self) -> bool:
        return self.state() in ("inactive", "failed") and not self.is_queued()

    def is_queued(self) -> bool:
        """Whether systemd has yet to start it: whoever asked may have ended since."""
        ask = ("show", "-p", "Job", "--value", self.unit)
        return run("systemctl", *self.manager, *ask).stdout.strip() not in ("", "0")

    def invocation(self) -> str:
        """The id that systemd gives to each start of a unit."""
        ask = ("show", "-p", "InvocationID", "--value", self.unit)
        return run("systemctl", *self.manager, *ask).stdout.strip()

    def stop(self) -> None:
        # -i: the words are aliases and functions of the interactive shell
        if not self.stopped():
            run("bash", "-ic", self.stop_word, seconds=300)
            wait_until(self.stopped, 300, f"{self.unit} stops")


def comfy(name: str, word: str) -> Service:
    unit = "comfyui@{}.service".format(name)
    return Service(unit, f"{word}-start", f"{word}-stop", 300)


SERVICES = {
    "llm": Service(
        "llama-server.service", "llm-start", "llm-stop", 1500, ("--system",)
    ),
    "comfy-image": comfy("image", "imgen"),
    "comfy-video": comfy("video", "vidgen"),
    "comfy-edit": comfy("edit", "photoedit"),
    "wolf": Service("wolf.service", "stream-start", "stream-stop", 1600),
}


def start_service(live: Live, name: str) -> list[int]:
    """Starts it beside miners on all cards. Returns the cards it has reserved."""
    service = SERVICES[name]
    if service.stopped():
        live.mine()
    if not service.stopped():  # the miners took a while
        raise Skipped(f"{service.unit} runs: somebody uses it")
    before = service.invocation()
    was = {"boot": live.p.boot_id, "before": before, "id": ""}
    # Wolf's service can end with containers and reservations left: see free_wolf().
    wolf = name == "wolf"
    live.save(started={name: was}, wolf=live.saved.get("wolf") or wolf)
    hold_signals(True)  # nothing comes between the start and the note whose it is
    job = Job("bash", "-ic", service.start_word)
    end = time.monotonic() + 30
    while (now := service.invocation()) in ("", before):
        if job.process.poll() is not None or time.monotonic() > end:
            break
        time.sleep(0.1)
    else:
        live.save(started={name: was | {"id": now}}, **({"wolf": now} if wolf else {}))
    hold_signals(False)
    job.good(service.seconds)
    ours, now = live.saved["started"][name]["id"], service.invocation()
    if ours and now != ours:
        raise Failed(f"{service.unit} has been started again")
    live.save(started={name: was | {"id": now}}, **({"wolf": now} if wolf else {}))
    wait_until(lambda: service.state() == "active", 30, f"{service.unit} is active")
    mark = "wolf" if name == "wolf" else service.unit

    def reserved():
        return [
            n for n in live.cards if any(mark in h.target for h in live.counting(n))
        ]

    wait_until(reserved, 30, "it reserves a card")
    time.sleep(1)  # each card has a file of its own
    return reserved()


def judge_cards(name: str, reserved: list, used: set, every: list, log: str) -> None:
    """Whether a service has reserved the cards it should, and uses no other."""
    if name == "llm":
        right = reserved == list(every)
    elif name == "wolf":  # it says which device files it opens
        nodes = re.search(r"/dev/nvidia(\d) \(NVENC also /dev/nvidia(\d)\)", log)
        right = nodes and set(reserved) == set(map(int, nodes.groups()))
    else:
        right = len(reserved) == 1
    if not right or not used <= set(reserved):
        raise Failed(f"it has reserved card {reserved} and uses {sorted(used)}")


def service_case(name: str):
    def test(live: Live) -> str:
        service, since = SERVICES[name], time.time()
        mine = start_service(live, name)
        began, first = time.monotonic(), service.invocation()
        used = set()
        # For a minute, and until it has a card, the LLM all of them. Wolf opens one only
        # for a player.
        needs = {"wolf": 0, "llm": len(live.cards)}.get(name, 1)
        while (spent := time.monotonic() - began) < 60 or len(used) < needs:
            if service.state() != "active" or service.invocation() != first:
                raise Failed(f"{service.unit} did not stay up")
            if beside := [n for n in mine if n in live.mined_on()]:
                raise Failed(f"a miner runs beside it on card {beside[0]}")
            if spent > 300:
                raise Failed(
                    f"it has opened {len(used)} GPUs within 300 s, not {needs}"
                )
            for n in live.cards:
                groups = map(cgroup_of, live.on_gpu(n))
                if any(group and not group.startswith(MINERS) for group in groups):
                    used.add(n)
            look()
            time.sleep(2)
        unit = "--user-unit" if "--user" in service.manager else "--unit"
        log = run(
            "journalctl", "-q", "-o", "cat", f"--since=@{since:.6f}", unit, service.unit
        )
        judge_cards(name, mine, used, list(live.cards), log.stdout)
        live.refusals(since)
        if service.state() != "active":
            raise Failed(f"{service.unit} did not stay up")
        live.stop_services()
        for n in mine:
            wait_until(lambda n=n: not live.counting(n), 30, f"card {n} is free again")
        return f"it had card {', '.join(map(str, mine))}"

    return test


for _name, _about, _longest in (
    ("llm", "the LLM starts as if there were no miners", 45),
    ("comfy-image", "so does ComfyUI for images", 25),
    ("comfy-video", "so does ComfyUI for videos", 25),
    ("comfy-edit", "so does ComfyUI for photos", 25),
    ("wolf", "so does Wolf", 45),
):
    _agreed = _name in ("comfy-edit", "wolf")
    case(_name, _about, _longest, real=True, agreed=_agreed)(service_case(_name))


# The upgrade scripts. Only copies of them are run, in which the LLM is a unit of ours,
# and in a mount namespace of their own. There every package program is a stand-in of
# ours, whatever path or sudo leads to it, and sudo is a gate that lets nothing through
# but what this needs. Kernel modules cannot be loaded there either.

PACKAGE_PROGRAMS = """aptitude aptitude-curses apt apt-get dpkg dpkg-deb dkms
    update-initramfs mkinitramfs update-grub""".split()
# $1: our package program, $2: our sudo, $3: where the real one goes, $4: the home folder,
# which cannot be written to but for $5 (its state folder, with the locks) and $6 (ours).
# Nor can the list of installed packages, and $7, the nightly upgrade's mark in $5.
SEALED = r"""
set -e
mount --bind "$4" "$4"
mount -o remount,bind,ro "$4"
for folder in "$5" "$6"; do
    mount --bind "$folder" "$folder"
    mount -o remount,bind,rw "$folder"
done
for program in %s; do
    for folder in /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin; do
        [ ! -e "$folder/$program" ] || mount --bind "$1" "$folder/$program"
        [ ! -e "$folder/$program" ] || cmp -s "$1" "$folder/$program"
    done
done
for real in /var/lib/dpkg "$7"; do
    mount --bind "$real" "$real"
    mount -o remount,bind,ro "$real"
done
mount --bind /usr/bin/sudo "$3"
mount --bind "$2" /usr/bin/sudo
shift 7
exec "$@"
"""


# Of the only Python code that a copy may run as root: under_dpkg_lock() of the nightly
# upgrade, read on 2026-12-22. It takes the lock that it is given, runs the program that it
# is given and passes signals on. After a change read it again before you put its hash here.
WRAPPER = "296dffd6ec731a3488f8d2697991c616a089961ec864132143e5d5257dc192e6"


def may_sudo(words: list[str]) -> bool:
    """What a copy may do as root."""
    if words[:1] == ["-n"]:
        words = words[1:]
    if words and Path(words[0]).name == "gpu-yield" and "--" in words:
        words = words[words.index("--") + 1 :]
    if words[:1] == ["env"]:
        words = words[1:]
        while words and re.match(r"(DEBIAN_FRONTEND|LC_ALL)=", words[0]):
            words = words[1:]
    # The nightly's own wrapper: python3 -I -c CODE LOCK SECONDS PROGRAM...
    if words[:3] == ["python3", "-I", "-c"] and words[4:5] == [str(WORK / "dpkg.lock")]:
        if hashlib.sha256(words[3].encode()).hexdigest() != WRAPPER:
            return False
        words = words[6:]
    if not words:
        return False
    name, rest = words[0], words[1:]
    if name == "fuser":
        return all(word.startswith("/dev/nvidia") for word in rest)
    if name == "systemctl":
        known = ("--no-block", "--job-mode=replace-irreversibly")
        units = [word for word in rest[1:] if word not in known]
        ours = rf"{re.escape(LLM_STAND_IN)}|wangcoin-miner@\d\.service"
        good = all(re.fullmatch(ours, unit) for unit in units)
        return rest[:1] in (["start"], ["stop"]) and bool(units) and good
    return name in PACKAGE_PROGRAMS


def changed(text: str, changes: dict[str, str]) -> str:
    """A script with exactly these lines replaced, each of which has to be there once."""
    kept = text
    for old, new in changes.items():
        text, found = re.subn(old, lambda _, new=new: new, text, flags=re.M)
        kept = re.sub(old, "", kept, flags=re.M)
        if found != 1:
            raise Failed(f"cannot make a safe copy: {found} times {old}")
    code = "\n".join(x for x in kept.splitlines() if not x.lstrip().startswith("#"))
    foreign = r"llama-server|\.telegram\.|telegram-|\.env\b|claude|codex|\bnpm\b"
    foreign += "|last-complete"
    if left := re.search(foreign, code):
        raise Failed(f"cannot make a safe copy: it still has {left[0]}")
    return text


LLM_LINE = {r'^LLM_UNIT="llama-server\.service"$': f'LLM_UNIT="{LLM_STAND_IN}"'}
NIGHTLY_HEAD = """#!/usr/bin/env bash
set -euo pipefail
exec 8>>"{lock}"
flock -n 8 || exit 75
WARNINGS=()
APT_ENV=(env DEBIAN_FRONTEND=noninteractive)
notify_telegram() {{ :; }}
"""


def upgrade_copy(text: str) -> str:
    return changed(text, LLM_LINE)


def nightly_copy(text: str, lock: Path) -> str:
    """Its GPU part: from the first GPU check to where it upgrades other things."""
    first = "# --- No package transaction while a GPU job runs ---"
    _, begin, rest = text.partition(first)
    part, end, _ = rest.partition("# --- AI stack")
    if not begin or not end:
        raise Failed("cannot make a safe copy: its parts are not where they were")
    changes = LLM_LINE | {
        # Only a whole nightly upgrade gets there. This one must not count as one.
        r"^    echo .* > \S*/last-complete\"$": "    :",
        r"^GU_DPKG_LOCK=.*$": f"GU_DPKG_LOCK={WORK / 'dpkg.lock'}",
        # For the checks of another tool, one build as they would start it.
        r"^gpu_unlock_initramfs_check \|\| true$": "under_dpkg_lock update-initramfs",
        r"^gpu_unlock_boot_check \|\| true$": ":",
    }
    return NIGHTLY_HEAD.format(lock=lock) + first + changed(part, changes)


def stand_ins(file: Path | None = None) -> list[dict]:
    """What each package stand-in has noted: name, args, pids, time, and when it had
    `ended`, unless it was killed."""
    file = file or WORK / "stand-in.log"
    lines = file.read_text().splitlines() if file.exists() else []
    entries = [json.loads(line) for line in lines]
    ends = {entry["pid"]: entry["ended"] for entry in entries if "ended" in entry}
    found = [entry for entry in entries if "name" in entry]
    return [x | ({"ended": ends[x["pid"]]} if x["pid"] in ends else {}) for x in found]


def at_work() -> set[int]:
    """The processes of package programs that live."""
    return {pid for x in stand_ins() for pid in x["pids"] if alive(pid)}


def llm_starts() -> list[dict]:
    return [json.loads(x) for x in (WORK / "llm.log").read_text().splitlines()]


def start_llm_stand_in(live: Live) -> None:
    """A unit in the LLM's place that notes at each start whether its GPU job got its
    locks and whether an upgrade still reserves the cards."""
    write(WORK / "llm.log", "")
    text = f"""[Unit]
Description=stand-in for the LLM in a live test of wangcoin
[Service]
Type=oneshot
RemainAfterExit=yes
User={live.host["user"]}
ExecStart=/usr/bin/python3 -I {ME} _llm {WORK} {live.gpu_job}
"""
    live.add_unit(LLM_STAND_IN, text)
    root("systemctl", "restart", LLM_STAND_IN)


def as_me() -> tuple:
    """What a command of root's starts with to run a program as this user again."""
    me = pwd.getpwuid(os.getuid())
    return (
        *("setpriv", "--bounding-set=-sys_module"),
        *("--reuid", me.pw_uid, "--regid", me.pw_gid, "--init-groups"),
        *("env", "-i", f"{MARK}=1", f"HOME={me.pw_dir}", f"USER={me.pw_name}"),
        *(f"LOGNAME={me.pw_name}", "LANG=C.UTF-8"),
        "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
        f"XDG_RUNTIME_DIR={os.environ['XDG_RUNTIME_DIR']}",
    )


def start_copy(live: Live, name: str, setup: dict) -> tuple[Job, int]:
    """Runs the test copy of an upgrade script, without a terminal. Returns the pid of
    the script itself too."""
    text = live.gpu_yield.with_name(name).read_text()
    if name == "systemupgrade":
        text = upgrade_copy(text)
    else:
        text = nightly_copy(text, run_lock(live.host))
    pid = WORK / "copy.pid"
    pid.unlink(missing_ok=True)
    head, _, rest = text.partition("\n")
    copy = write(
        WORK / "copy", f"{head}\necho $$ >{pid}.new; mv {pid}.new {pid}\n{rest}"
    )
    copy.chmod(0o755)
    program = f'#!/bin/sh\nexec /usr/bin/python3 -I {ME} _stand-in {WORK} "$0" "$@"\n'
    write(WORK / "package-program", program, 0o755)
    write(WORK / "stand-in.json", json.dumps(setup))
    write(WORK / "stand-in.log", "")
    (WORK / "refused.log").unlink(missing_ok=True)
    gate = f'#!/bin/sh\nexec /usr/bin/python3 -I {ME} _sudo {WORK} "$@"\n'
    write(WORK / "gate-program", gate, 0o755)
    write(WORK / "gate/sudo", "")
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    job = Job(
        *("sudo", "-n", "unshare", "--mount", "--propagation", "slave"),
        *("sh", "-c", SEALED % " ".join(PACKAGE_PROGRAMS), "sh"),
        *(WORK / "package-program", WORK / "gate-program", WORK / "gate/sudo"),
        *(home, home / ".local/state", WORK),
        run_lock(live.host).with_name("last-complete"),
        *(*as_me(), copy),
    )
    live.copy = job

    def there():
        if job.process.poll() is not None:
            raise Failed(job.why())
        return pid.exists()

    wait_until(there, 30, "the copy starts")
    return job, int(pid.read_text())


def rehearse(live: Live, name: str, pending=True, act=None, stranger=False) -> dict:
    """One run of a copy beside miners on all cards, and what it did. As long as a process
    of a package program lives, no card may be mined on or sampled; `act` gets the pid of
    the script and of the program that installs."""
    start_llm_stand_in(live)
    other = None
    if stranger:  # started past gpu-job: such a job defers an upgrade
        card, *rest = live.cards
        env = {"CUDA_VISIBLE_DEVICES": live.cards[card]}
        other = Job(live.gputest, "alloc", 1, "--hold", 600, env=env)
        other.until("ms=", 30)
        live.mine(*rest)
    else:
        live.mine()
    setup = {"pending": pending, "seconds": 10, "closes": False}
    job, script = start_copy(live, name, setup)
    end, acted = time.monotonic() + 600, False

    while at_work() or job.process.poll() is None:
        now = at_work()
        beside = live.mined_on()
        reserved = live.counting("maintenance")
        if now & at_work() and (beside or not reserved):
            what = f"a miner on card {beside[0]}" if beside else "no reservation"
            raise Failed(f"{name}: {what} while a package program runs")
        if now and (why := live.why_no_sample()) != "maintenance" and now & at_work():
            raise Failed(
                f"{name}: a GPU sample was tried beside a package program: {why}"
            )
        # The reservation holds this lock shared, so no sample can have it.
        if now and not can_share(live.p.state / "sampler") and now & at_work():
            raise Failed(f"{name}: a GPU sample runs beside a package program")
        installs = [x for x in stand_ins() if installing(x)]
        if act and installs and not acted:
            acted = True
            act(script, installs[0]["pids"][0])
        if time.monotonic() > end:
            raise Failed(f"{name} has not ended within 600 s")
        look()
        time.sleep(0.2)
    if other:
        kill(other.process.pid)
    wait_until(lambda: not live.counting("maintenance"), 15, "the reservation ends")
    result = {
        "status": job.process.returncode,
        "programs": stand_ins(),
        "llm": llm_starts(),
        "output": [line for _, line in job.lines],
    }
    live.figures[f"{name} {len(live.figures)}"] = result
    if (refused := WORK / "refused.log").exists():
        asked = refused.read_text().splitlines()[0]
        raise Failed(
            f"{name}: the copy wanted something as root that it must not: {asked}"
        )
    for start in result["llm"]:
        if start["gpu_job"] or start["reserved"]:
            raise Failed(f"{name}: the LLM came back too early: {start}")
    return result


def can_share(lock: Path) -> bool:
    with open(lock, "rb") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def installing(entry: dict) -> bool:
    upgrades = entry["name"] == "aptitude" and "full-upgrade" in entry["args"]
    return upgrades and bool(entry["pids"])


def expect(name: str, result: dict, installs: int, starts: int, status: tuple) -> None:
    """`starts` counts the one before the copy ran. Whatever comes after an install has to
    wait for its last process, the LLM included."""
    found = [x for x in result["programs"] if installing(x)]
    said = (result["output"] or ["nothing"])[-1]
    if (len(found), len(result["llm"])) != (installs, starts):
        raise Failed(
            f"{name}: {len(found)} installs and {len(result['llm']) - 1} LLM starts, not "
            f"{installs} and {starts - 1}; it said last: {said}"
        )
    if result["status"] not in status:
        raise Failed(f"{name}: it ended with {result['status']}; it said last: {said}")
    for install in found:
        end = install.get("ended", install["time"])
        after = [x for x in result["programs"] if x["time"] > install["time"]]
        after += result["llm"][1:]
        if early := [x for x in after if x["time"] < end]:
            what = early[0].get("name", "the LLM")
            raise Failed(f"{name}: {what} came before the install had ended")
    # update-initramfs stands for the checks of another tool, which may come after it.
    works = [
        x for x in result["programs"] if x["pids"] and x["name"] != "update-initramfs"
    ]
    never = float("inf")
    came = result["llm"][-1]["time"]
    if starts > 1 and any(x.get("ended", never) > came for x in works):
        raise Failed(f"{name}: the LLM came before the last package program had ended")


def term_to_sudo(script: int, program: int) -> None:
    above = [pid for pid in lineage(program, script) if name_of(pid) == "sudo"]
    if not above:
        raise Failed("there is no sudo in front of the install")
    kill(above[-1], signal.SIGTERM)
    wait_until(lambda: not alive(program), 5, "TERM to sudo ends the install")


@case(
    "upgrade", "a manual package upgrade has the cards until its last process ends", 30
)
def upgrade(live: Live) -> str:
    expect("normal", rehearse(live, "systemupgrade"), 1, 2, (0,))
    result = rehearse(live, "systemupgrade", act=term_to_sudo)
    expect("TERM to sudo", result, 1, 2, (3,))  # its own status for a failed install
    return "normal; TERM to sudo"


@case("nightly", "so has the nightly one, however it ends", 60)
def nightly(live: Live) -> str:
    name = "nightly-upgrade.sh"
    killed = (-signal.SIGKILL, 128 + signal.SIGKILL)
    ways = {  # what to do differently; installs; LLM starts with the first one; status
        "normal": ({}, 1, 2, (0,)),
        "nothing pending": ({"pending": False}, 0, 1, (0,)),
        "deferred": ({"stranger": True}, 0, 2, (0,)),
        "TERM": ({"act": lambda x, _: kill(x, signal.SIGTERM)}, 1, 2, (143,)),
        "KILL": ({"act": lambda x, _: kill(x)}, 1, 1, killed),
        "TERM to sudo": (
            {"act": term_to_sudo},
            1,
            2,
            (0,),
        ),  # it goes on with a warning
    }
    for way, (how, installs, starts, status) in ways.items():
        result = rehearse(live, name, **how)
        expect(way, result, installs, starts, status)
        works = [x["name"] for x in result["programs"] if x["pids"]]
        if way == "deferred" and set(works) - {"update-initramfs"}:  # see expect()
            raise Failed("deferred: a package program worked beside a GPU job")
        builds = [x for x in result["programs"] if x["name"] == "update-initramfs"]
        if way in ("normal", "nothing pending", "TERM to sudo") and not builds:
            raise Failed(f"{way}: it did not get to its last GPU step")
    return ", ".join(ways)


@case("controller", "without a working controller there are no miners", 30, real=True)
def controller(live: Live) -> str:
    took = {}
    for how in ("KILL", "STOP", "restart"):
        before = live.mine()
        live.expect_start()
        begin, asked = time.monotonic(), time.time()
        if how == "restart":
            root("systemctl", "restart", CONTROLLER, seconds=120)
        else:
            root("systemctl", "kill", "--kill-whom=main", "-s", how, CONTROLLER)

        def ended(before=before):
            old = any(alive(pid) for pids in before.values() for pid in pids)
            return not old and not live.mined_on()

        # The watchdog allows 30 s since the last sign of life; one more to kill.
        wait_until(ended, 31, f"{how}: the miners end")
        took[how] = round(time.monotonic() - begin, 1)
        live.figures["seconds"] = took
        if took[how] > 31:
            raise Failed(f"{how}: the miners ended after {took[how]} s; allowed: 30 s")
        if how != "restart":
            root("systemctl", "kill", "-s", "KILL", CONTROLLER, ok=None)
            live.restart_controller()
        else:
            nothing_starts(live, "right after a restart", "status=226/", asked)
    live.mine()
    root("rm", "-f", live.p.state / "enabled")
    live.gone(live.cards, 30)
    nothing_starts(live, "while mining is switched off", "unmet condition check")
    live.restart_controller()
    return ", ".join(f"{how} {s} s" for how, s in took.items())


def nothing_starts(
    live: Live, when: str, why: str, restarted: float | None = None
) -> None:
    """No miner runs, and systemd itself gives the reason why. With `restarted`, the time
    just before the controller's restart, one more end is good: the controller says that
    it stopped the miner, which it may do before systemd gets to the reason, and systemd
    has finished no start of that miner since."""
    n = min(live.cards)
    since, unit = time.time(), cards.miner_unit(n)
    root("systemctl", "start", unit, ok=None)
    said = lambda: why in live.journal(since, "_PID=1", f"UNIT={unit}")  # noqa: E731
    what = f"{when}: systemd says {why!r} about a miner's start"
    try:
        wait_until(said, 10, what)
    except Failed as error:
        # Another failure than the 10 s without that text stays what it is.
        if restarted is None or str(error) != f"{what}: not within 10 s":
            raise
        done = ("JOB_TYPE=start", "JOB_RESULT=done")
        if live.journal(restarted, f"UNIT={unit}", *done):
            raise Failed(f"systemd has started a miner {when}") from None
        stops = live.journal(restarted, f"_SYSTEMD_UNIT={CONTROLLER}").splitlines()
        if not any(line.startswith(f"card {n}: stop:") for line in stops):
            raise
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if live.pids(n):
            raise Failed(f"a miner was started {when}")
        time.sleep(0.02)


# --- jobs whose launchers are killed

WORKER = """#!/bin/sh
# a shell whose GPU program lives on alone, without any descriptor, when this is killed
{gputest} late {seconds} {gib} --hold {hold} &
echo $! >{pid}.new
mv {pid}.new {pid}
wait
"""


def worker_script(live: Live, seconds: int, gib=2, hold=10, path: Path | None = None):
    """The script, and the file that gets its worker's pid."""
    pid = WORK / "worker.pid"
    pid.unlink(missing_ok=True)
    values = {"seconds": seconds, "gib": gib, "hold": hold, "pid": pid}
    text = WORKER.format(gputest=path or live.gputest, **values)
    return write(WORK / "worker", text, 0o755), pid


def worker_of(job: Job, pid: Path) -> int:
    def there():
        if job.process.poll() is not None:
            raise Failed(job.why())
        return pid.exists()

    wait_until(there, 60, "the worker starts")
    return int(pid.read_text())


def whisper_copy(text: str) -> str:
    """The subtitle job with our own folders, and with a worker of ours as the program
    that would transcribe."""
    return changed(
        text,
        {
            r"^TMP_BASE=.*$": f"TMP_BASE={WORK / 'whisper'}",
            r"^LOG_DIR=.*$": f"LOG_DIR={WORK / 'whisper'}",
            r"^VENV_QWEN=.*$": f"VENV_QWEN={WORK / 'venv'}",
        },
    )


def package_alone(live: Live, worker: int, seconds: float) -> bool:
    """As Live.alone(), but opens no GPU itself: a package program may replace the driver.
    The worker has none of the locks left, only its registration."""
    end = time.monotonic() + seconds
    while alive(worker):
        beside, reserved = live.mined_on(), live.counting("maintenance")
        why = live.why_no_sample()
        if (beside or not reserved or why != "maintenance") and alive(worker):
            what = f"a miner on card {beside[0]}" if beside else "no reservation"
            what = what if beside or not reserved else f"a GPU sample was tried: {why}"
            raise Failed(f"{what} while a package program runs")
        look()
        if time.monotonic() > end:
            raise Failed(f"the worker has not ended within {seconds} s")
        time.sleep(0.5)
    return True


def start_subtitles(live: Live) -> tuple[int, int]:
    program, pid = worker_script(live, 35)
    write(WORK / "venv/bin/python", f"#!/bin/sh\n. {program}\n", 0o755)
    text = whisper_copy(live.gpu_yield.with_name("whisper-job").read_text())
    copy = write(WORK / "whisper-job", text, 0o755)
    tone = WORK / "tone.wav"
    with wave.open(str(tone), "wb") as file:
        file.setparams((1, 2, 16000, 0, "NONE", None))
        file.writeframes(bytes(2 * 16000))
    env = {"SSH_ORIGINAL_COMMAND": "lang=en wait=60"}  # not about its two seconds
    with tone.open("rb") as file:
        job = Job(copy, env=env, stdin=file)
    return job.process.pid, worker_of(job, pid)


@case("survivors", "a job whose launchers are killed keeps its cards to its end", 60)
def survivors(live: Live) -> str:
    card = min(live.cards)

    def start_job():
        program, pid = worker_script(live, 35)
        job = live.job(program, card=card)
        return job.process.pid, worker_of(job, pid)

    def start_upgrade():
        start_llm_stand_in(live)
        setup = {"pending": True, "seconds": 45, "closes": True}
        _, script = start_copy(live, "systemupgrade", setup)
        what = "the copy installs"
        wait_until(lambda: any(map(installing, stand_ins())), 120, what)
        return script, next(filter(installing, stand_ins()))["pids"][1]

    def start_whisper():
        return start_subtitles(live)

    every, first = slice(None), slice(0, 1)
    rounds = [  # who starts it, who of its launchers is killed, whether the controller
        ("gpu-job, launcher", start_job, first, False),  # is started again meanwhile
        ("gpu-job, holder", start_job, slice(1, 2), False),
        ("gpu-job, shell", start_job, slice(-1, None), False),
        ("gpu-job, all", start_job, every, False),
        ("gpu-job, all, new controller", start_job, every, True),
        ("whisper-job, all", start_whisper, every, False),
        ("whisper-job, all, new controller", start_whisper, every, True),
        ("upgrade, all", start_upgrade, every, False),
        ("upgrade, all, new controller", start_upgrade, every, True),
    ]
    for what, start, victims, restart in rounds:
        minors = [card] if start is start_job else list(live.cards)
        live.mine()
        launcher, worker = start()
        begin = time.monotonic()
        above = lineage(worker, launcher)
        live.figures[what] = [name_of(pid) for pid in above]
        for pid in above[victims]:  # within a second: the worker has just been forked
            kill(pid)
        if restart:
            live.restart_controller()
        if victims == every and (code := live.late_start(card)) != 76:
            raise Failed(f"{what}: a late miner start ended with {code}, not 76")
        if not alive(worker):
            raise Failed(f"{what}: the worker ended with its launchers")
        try:
            if start is start_upgrade:
                seen = package_alone(live, worker, 120)
            else:
                seen = live.alone(minors, worker, 120)
        except Failed as error:
            raise Failed(f"{what}: {error}") from None
        # Each takes 45 s: the upgrade's sleeps, the others wait 35 s and use a GPU for 10.
        if time.monotonic() - begin < 43:
            raise Failed(f"{what}: the worker ended before its work was done")
        if not seen:
            raise Failed(f"{what}: the worker never got its GPU")
        live.tidy()
    return f"{len(rounds)} ways"


@case(
    "late",
    "a job that opens its GPU after three minutes still has it",
    40,
    idle=IDLE_S,
)
def late(live: Live) -> str:
    *others, card = live.cards  # the first one is where others look for a free card
    live.decide(profile=live.profile, cards=None)
    program, pid = worker_script(live, IDLE_S + 60, 20, 30)
    job = live.job(program, card=card)
    worker = worker_of(job, pid)
    for one in lineage(worker, job.process.pid):
        kill(one)
    mined, most = set(), 0

    def look():
        nonlocal most
        if worker not in live.on_gpu(card):
            mined.update(n for n in others if live.pids(n) & live.on_gpu(n))
        most = max(most, live.memory()[card][0])

    if not live.alone([card], worker, 900, also=look) or most < 20 << 10:
        raise Failed("the worker did not get its 20 GiB")
    if not mined:
        raise Failed("no other card was mined on either, so this says nothing")
    return f"meanwhile card {', '.join(map(str, sorted(mined)))} was mined on"


def installer(action: str, ok=(0,)):
    return root(REPO / "src/install.py", action, seconds=300, ok=ok)


def uninstall(live: Live) -> None:
    """Only what this repository is sure to install again as it was."""
    ours = "wangcoin-miner@.service.d/endpoints.conf"
    folders = [x for x in ETC_UNITS.glob("wangcoin*") if x.is_dir()]
    found = [
        x / name for x in (*folders, ETC, ETC / "payout") for name in os.listdir(x)
    ]
    known = (ETC_UNITS / ours, ETC / "host.json", ETC / "payout")
    if others := [str(x) for x in found if x not in known]:
        raise Skipped(f"uninstalling would delete {others[0]} for good")
    if live.host["profiles"] != ["fake"]:
        raise Skipped("real miners are installed, whose archives may be gone")
    if not Path("/usr/bin/gcc").exists():
        raise Skipped("gputest could not be built again: there is no gcc")
    done = installer("check", ok=None)
    if done.returncode:
        raise Skipped(f"not what this repository installs: {done.stdout.strip()}")
    live.save(uninstalled=True)
    installer("uninstall")


@case(
    "install-race",
    "installing beside a job that has yet to open its GPU",
    50,
    agreed=True,
)
def install_race(live: Live) -> str:
    card = max(live.cards)  # as in `late`
    program = shutil.copy(live.gputest, WORK / "gputest")  # `uninstall` removes it
    # Its launcher is killed, and nothing shows that it will use a GPU.
    uninstall(live)
    script, pid = worker_script(live, 180, 20, 30, path=program)
    job = live.job(script, card=card)
    worker = worker_of(job, pid)
    for one in lineage(worker, job.process.pid):
        kill(one)
    installer("install")
    live.install_again()
    # What runs in the miner's place leaves room. Beside a miner that has filled the card
    # no program can open it, and the controller sees only those that have.
    test = {"id": live.next_number(), "args": "alloc 2 --hold 900"}
    live.decide(profile=None, tests={str(card): test})
    what = "something runs in the miner's place"
    there = lambda: live.memory()[card][0] > 2000 and live.pids(card)  # noqa: E731
    miner = wait_until(there, 60, what)
    if worker in live.on_gpu(card):
        raise Failed("the worker had opened its GPU before anything ran beside it")

    def opens() -> bool:
        there = worker in live.on_gpu(card)
        if not there and not any(map(alive, miner)):
            raise Failed("what ran in the miner's place had ended before that")
        return there

    wait_until(opens, 200, "the worker opens its GPU")
    begin = time.monotonic()
    wait_until(lambda: not any(map(alive, miner)), 10, "the miner beside it ends")
    took = time.monotonic() - begin
    most = 0

    def look():
        nonlocal most
        most = max(most, live.memory()[card][0])

    live.alone([card], worker, 120, also=look)
    if most < 20 << 10:
        raise Failed("the worker did not keep its 20 GiB")
    live.tidy()

    # Its launcher lives, and with it the locks that the installer needs.
    uninstall(live)
    script, pid = worker_script(live, 660, 20, 20, path=program)
    job = live.job(script, card=card)
    worker = worker_of(job, pid)
    locks = [Path(x) for x in live.host["install_locks"] if "/gpu-" in x]
    if all(cards.lock_is_free(file) for file in locks if file.exists()):
        raise Failed("the job holds none of the locks that the installer takes")
    refused, begin = 0, time.monotonic()
    # An attempt takes 300 s at most, and the worker 680: so none goes on when it ends.
    while time.monotonic() - begin < 360:
        done = installer("install", ok=(0, 2))
        if not done.returncode:
            raise Failed("it was installed while the job was still waiting")
        refused += 1
        if not re.search(r"gpu-\w+\.lock is held", done.stderr):
            raise Failed(f"install refused for another reason: {done.stderr.strip()}")
        for _ in range(10):
            look()
            time.sleep(2)
    job.good(600)
    again = lambda: not installer("install", ok=(0, 2)).returncode  # noqa: E731
    wait_until(again, 120, "after the job it can be installed")
    live.install_again()
    return f"the miner left after {took:.1f} s; install refused {refused} times"


# Makes no scope, but notes the name that gpu-yield will give the registration instead.
NO_BUS = """#!/bin/sh
for word; do
    case $word in gpu-yield-*.scope)
        word=${{word#gpu-yield-}}
        printf 'no-scope-%s' "${{word%.scope}}" >{file} ;;
    esac
done
exit 1
"""


def no_scope_name() -> Path:
    return WORK / "no-scope"


@case(
    "no-scope",
    "a job for which systemd makes no scope is registered all the same",
    30,
    alerts=True,
)
def no_scope(live: Live) -> str:
    card, since = min(live.cards), time.time()
    live.mine()
    no_scope_name().unlink(missing_ok=True)
    live.save(no_scope=True)
    text = NO_BUS.format(file=no_scope_name())
    broken = write(WORK / "nobus/busctl", text, 0o755).parent
    script, pid = worker_script(live, 35)
    job = live.job(script, card=card, env={"PATH": f"{broken}:{os.environ['PATH']}"})
    worker = worker_of(job, pid)
    held = live.counting(card)
    kinds = [(hold.kind, hold.label) for hold in held]
    if kinds != [("sticky", "no-scope")] or not live.is_scopeless(held[0]):
        raise Failed(f"its registration is {held}")
    if "no systemd scope" not in live.journal(since, "-t", "gpu-yield"):
        raise Failed("gpu-yield did not say that there is no scope")
    for one in lineage(worker, job.process.pid):
        kill(one)
    if not live.alone([card], worker, 120):
        raise Failed("the worker never got its GPU")
    if (code := live.late_start(card)) != 76:
        raise Failed(f"a late miner start ended with {code}, not 76")
    run(live.gpu_yield, "--release", held[0].target)
    live.mine(card)
    return "until it is released"


@case("no-registration", "a job that cannot be registered is refused", 30, alerts=True)
def no_registration(live: Live) -> str:
    card = min(live.cards)
    live.mine()
    # Only this job sees the folder read-only: it has a mount namespace of its own.
    seal = 'mount --bind "$1" "$1"; mount -o remount,bind,ro "$1"; shift; exec "$@"'
    job = Job(
        *(*SUDO, 60, "unshare", "--mount", "--propagation", "slave"),
        *("sh", "-ec", seal, "sh", live.p.state / f"holds/{card}", *as_me()),
        *(f"CUDA_VISIBLE_DEVICES={live.cards[card]}", live.gpu_job, "echo", "it ran"),
    )
    code = job.end(60)
    if code != 76 or job.find("it ran"):
        raise Failed(f"{job.why()}; allowed: 76")
    live.job("true", card=card).good(60)
    return "76"


def wolf_drop_in() -> Path:
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user"
    return folder / "wolf.service.d/live-test.conf"


def somebody_plays() -> bool:
    """Wolf gives each game a container of its own."""
    ask = ("docker", "ps", "-q", "--filter", "name=^WolfMinecraft_")
    return bool(run(*ask).stdout.strip())


def wolf_down() -> None:
    """Wolf's own cleanup, which also gives its cards back."""
    ask = ("show", "-p", "ExecStart", "--value", "wolf.service")
    shown = run("systemctl", "--user", *ask).stdout
    folder = re.search(r"path=(\S+)/wolf-up\.sh ", shown)[1]
    run(f"{folder}/wolf-down.sh", seconds=200)


@case(
    "wolf-dead",
    "Wolf's cards stay reserved if it dies without cleaning up",
    50,
    agreed=True,
)
def wolf_dead(live: Live) -> str:
    if not SERVICES["wolf"].stopped():
        raise Skipped("Wolf runs: somebody uses it")
    mine = start_service(live, "wolf")
    if who := live.foreign():
        raise Skipped(who)

    def still_ours():
        if SERVICES["wolf"].invocation() != live.saved["started"]["wolf"]["id"]:
            raise Failed("Wolf has been started again")
        if somebody_plays():
            raise Skipped("somebody plays on Wolf")

    still_ours()
    live.break_wolf()
    still_ours()  # that took a moment
    run("systemctl", "--user", "kill", "--kill-whom=main", "-s", "KILL", "wolf.service")
    wait_until(SERVICES["wolf"].stopped, 300, "Wolf's service ends")
    time.sleep(2)  # its last child may still hold the locks for half a second
    for when in ("after its death", "with a new controller"):
        for n in mine:
            if (code := live.late_start(n)) != 76:
                raise Failed(
                    f"card {n}, {when}: a late start ended with {code}, not 76"
                )
        live.restart_controller()
    live.free_wolf()
    for n in mine:
        if live.counting(n) or live.late_start(n):
            raise Failed(f"card {n} is still reserved after Wolf's cleanup")
    live.save(started={})
    return f"card {', '.join(map(str, mine))}: 76 until the release"


@case("residue-evict", "a job stops the memory test, which then is still due", 30)
def residue_evict(live: Live) -> str:
    card = min(live.cards)
    live.mine(card)
    record = live.p.state / f"state/residue/{card}"
    live.decide(profile=None)
    live.gone([card], 30)
    old = live.make_record_old(card)
    since = time.time()
    live.decide(profile=live.profile, cards=[card])
    testing = "tests whether GPU memory"
    what = "the memory test starts"
    wait_until(lambda: testing in live.card(card).get("why", ""), 60, what)
    wait_until(lambda: live.on_gpu(card), 60, "the memory test uses the card")
    testers = live.pids(card)
    job = live.job(live.gputest, "alloc", ALLOC, "--hold", 10, card=card)
    took = job.until("ms=", 60)[0]
    if not testers or any(map(alive, testers)):
        raise Failed("the job runs beside the memory test")
    used_card(live, job, card)
    job.good(60)
    if record.read_text() != old:
        raise Failed("the test that was interrupted has left a record")
    if took > 5:
        raise Failed(f"the job had its card after {took:.1f} s; allowed: 5 s")
    wait_until(lambda: record.read_text() != old, 900, "the memory test is made up for")
    if record.read_text().split()[2:] not in (["clean"], ["wipe"]):
        raise Failed(f"the test then said {record.read_text().split()[2:]}")
    live.figures["said"] = live.said(card, since)
    return f"evicted after {took:.1f} s"


@case(
    "unkillable",
    "a miner or sample that cannot be killed: refused in time",
    30,
    alerts=True,
)
def unkillable(live: Live) -> str:
    card, frozen, image = min(live.cards), WORK / "frozen", WORK / "frozen.img"
    frozen.mkdir(exist_ok=True)
    image.unlink(missing_ok=True)
    run("truncate", "-s", "64M", image)
    run("/usr/sbin/mkfs.ext4", "-q", "-F", image)
    root("mount", "-o", "loop", image, frozen)
    root("chown", os.getuid(), frozen)
    ran = ("echo", "it ran")
    yields = (live.gpu_yield, "--cards", "all", "--maintenance", "--", *ran)
    took = {}

    def stuck(lock: Path | None) -> int:
        """A process that writes to the frozen file system. SIGKILL does not end it."""
        words = ("/usr/bin/python3", "-I", ME, "_write", frozen / "file", lock or "")
        job = Job(*words, stdin=subprocess.PIPE)
        job.until("ready", 20)
        if lock is None:
            procs = live.p.cgroup / MINERS[1:] / cards.miner_unit(card) / "cgroup.procs"
            root("tee", procs, text=f"{job.process.pid}\n")
        root("fsfreeze", "-f", frozen)
        job.process.stdin.write("go\n")
        job.process.stdin.flush()
        pid = job.process.pid
        wait_until(lambda: _stat(pid)[:1] == ["D"], 10, "the writer hangs")
        return pid

    for what in ("a miner", "a sample"):
        if what == "a miner":
            live.mine(card)
            pid = stuck(None)
            job = live.job(*ran, card=card)
        else:
            live.stop_mining()
            pid = stuck(live.p.state / "sampler")
            job = Job(*yields)
        code = job.end(30)
        took[what] = round(time.monotonic() - job.begin, 1)
        live.figures["seconds"] = took
        if job.find("it ran"):
            raise Failed(f"{what} hangs: the job ran all the same")
        if code != 76 or not 9 <= took[what] <= 15:
            raise Failed(
                f"{what} hangs: exit {code} after {took[what]} s, not 76 at 10 s"
            )
        root("fsfreeze", "-u", frozen)
        wait_until(lambda pid=pid: not alive(pid), 20, "the thawed writer ends")
        live.job("true", card=card).good(60)
        Job(*yields).good(60)
    live.mine(card)
    return ", ".join(f"{what}: 76 after {s} s" for what, s in took.items())


@case("races", "1,000 times a miner's start and a job at the same moment", 120)
def races(live: Live) -> str:
    done, exits = 0, {}
    holder = ("/usr/bin/python3", "-I", ME, "_holder", live.p.cgroup, live.gputest)
    while done < RACES:
        # As a test, a miner starts at the controller's next look, without idle time.
        tests = {
            n: {"id": live.next_number(), "args": "mine --children 3"}
            for n in list(live.cards)[: RACES - done]
        }
        live.decide(profile=None, tests={str(n): test for n, test in tests.items()})
        jobs, end = {}, time.monotonic() + 60
        while left := tests.keys() - jobs.keys():
            for n in left:
                if (live.p.run / f"permit/{n}").exists():  # written just before a start
                    time.sleep(random.uniform(0, 0.1))
                    card = {"CUDA_VISIBLE_DEVICES": live.cards[n]}
                    jobs[n] = Job(live.gpu_yield, "--", *holder, n, env=card)
            if time.monotonic() > end:
                raise Failed(f"after {done}: no miner was started on card {min(left)}")
            if time.monotonic() > end - 50:  # not before: it would miss a start
                look()
            time.sleep(0.005)
        for n, job in jobs.items():
            if job.end(60) or not job.find("alone"):
                raise Failed(f"after {done}, card {n}: {job.why()}")

        def ended(tests=tests):
            found = {n: live.card(n).get("test", {}) for n in tests}
            return all(found[n].get("id") == tests[n]["id"] for n in tests) and found

        for test in wait_until(ended, 60, f"after {done}: the miners' ends").values():
            exits[str(test["exit"])] = exits.get(str(test["exit"]), 0) + 1
        done += len(tests)
        live.figures["exits"] = exits
    judge_exits(exits)
    return f"exit statuses of the miners: {exits}"


def judge_exits(exits: dict[str, int]) -> None:
    # Killed; or refused by `launch` or flock; or taken back before systemd began.
    if odd := exits.keys() - {"-9", "75", "76", "77", "0"}:
        raise Failed(f"a miner ended with {min(odd)}, which has another cause: {exits}")
    if exits.get("-9", 0) in (0, RACES):  # killed, so it had begun; the others had not
        raise Failed(f"they never met at the same moment: {exits}")


@case("net-restart", "every restart gets a new network and the pool's next address", 45)
def net_restart(live: Live) -> str:
    card = min(live.cards)
    live.mine(card)
    seen = [through_forwarder(card)]
    for count in range(RESTARTS):
        before = live.pids(card)
        live.decide(restart={str(card): live.next_number()})
        wait_until(lambda before=before: not live.pids(card) & before, 30, "it stops")
        what = f"restart {count + 1}: a new miner"
        wait_until(lambda: live.card(card).get("doing") == "mining", 90, what)
        wait_until(lambda: live.pids(card), 10, what)
        seen.append(through_forwarder(card))
        live.figures["seen"] = seen
        if not in_its_network(card, min(live.pids(card))):
            raise Failed(f"restart {count + 1}: the miner is not in its card's network")
        (old_net, old), (new_net, new) = seen[-2:]
        if new_net == old_net:
            raise Failed(f"restart {count + 1}: it got the old network")
        if new == old:
            raise Failed(f"restart {count + 1}: it got the same address again")
    live.decide(profile=None)  # and not stop_mining(), which would help
    live.gone([card], 30)

    def left():
        ask = ("list-units", "--plain", "--no-legend", "--state=active,activating")
        found = run("systemctl", *ask, "wangcoin-net@*", "wangcoin-fwd-*").stdout
        slice_ = cards.populated(live.p, "/wangcoinfwd.slice")
        return found.strip() or slice_ is not False

    wait_until(lambda: not left(), 90, "nothing of the network is left")
    return f"{RESTARTS} restarts"


# --- before and after a reboot


def boot_prepare(live: Live) -> int:
    if why := live.nightly_near(AHEAD):  # until then this test may keep miners running
        raise Refused(why)
    guard()
    try:
        live.begin()
        live.arm(idle=IDLE_S)
        live.decide(profile="fake")
        root(OPT / "bin/wangcoin-start")
        live.save(boot={"id": live.p.boot_id, "until": time.time() + AHEAD})
        hold_signals(True)  # it is done
    except BaseException:
        hold_signals(True)
        live.cleanup(final=True)
        raise
    print("reboot now, and within four hours: live.py boot check")
    return 0


def announced(live: Live) -> bool:
    """For all cards. Wolf's claim is only until it has registered those it takes."""
    claims = cards.live_claims(Path(live.host["claims"]), live.p.boot_id)
    if any(hold.target == "wolf" for n in live.cards for hold in live.counting(n)):
        claims = [name for name in claims if name != "wolf"]
    return bool(claims) or os.path.lexists(live.host["pause"])


def boot_check(live: Live) -> str:
    boot = live.boot
    if why := live.nightly_near(1800):
        raise Skipped(f"{why}; all is put back")
    if boot["id"] == live.p.boot_id:
        raise Skipped("there was no reboot since `boot prepare`; all is put back")
    if time.time() > boot["until"] - 900:
        raise Skipped("`boot prepare` was too long ago")
    for unit in (CONTROLLER, TIMER):
        if run("systemctl", "is-active", unit, ok=None).returncode:
            raise Failed(f"{unit} has not come back")
    if not Path("/dev/nvidia-uvm").exists():
        raise Failed("there is no /dev/nvidia-uvm")

    def starts(unit: str) -> list[float]:
        """When systemd had started it, in seconds since the boot."""
        match = ("-b", "-q", "-o", "json", f"UNIT={unit}", "JOB_TYPE=start")
        found = root("journalctl", *match, "JOB_RESULT=done", ok=(0, 1)).stdout
        return stamps(found, "__MONOTONIC_TIMESTAMP")

    live.find_cards()
    if odd := live.odd_cards():
        raise Failed(odd)
    for unit in (CONTROLLER, TIMER):
        begun = starts(unit)
        if not begun or begun[0] > 300:
            raise Failed(f"{unit} did not start with the boot")
    begun = starts(CONTROLLER)
    time.sleep(max(0, begun[0] + 720 - time.monotonic()))
    used, first = [], {}
    for n in live.cards:

        def waits(n=n):  # its unused time is still being counted
            return live.card(n).get("why", "").startswith("unused for ")

        wait_until(
            lambda: not waits(),
            IDLE_S + 60,
            f"card {n}: a miner after two unused minutes",
        )
        card = live.card(n)
        if found := starts(cards.miner_unit(n)):
            first[n] = found[0] - begun[0]
            if first[n] < IDLE_S:
                raise Failed(f"card {n}: a miner {first[n]:.0f} s after the controller")
        if card.get("doing") == "used":
            wait_until(lambda n=n: not live.pids(n), 10, f"card {n}: its miner leaves")
            if not (live.counting(n) or live.on_gpu(n) or announced(live)):
                raise Failed(f"card {n} counts as used: {card.get('why')}")
            used.append(n)
        elif card.get("doing") != "mining":
            raise Failed(f"card {n} is free and not mined on: {card.get('why')}")
        elif n not in first:
            raise Failed(f"card {n}: no start of its miner in the journal")
        else:
            there = lambda n=n: live.pids(n) & live.on_gpu(n)  # noqa: E731
            wait_until(there, 60, f"card {n}: a miner that uses it")
    live.figures["first miner after"] = first
    if len(used) == len(live.cards):
        raise Failed("every card is in use, so this says nothing")
    said = root("journalctl", "-b", "-q", "-o", "cat", "-t", "gpu-yield", ok=(0, 1))
    if refused := [x for x in said.stdout.splitlines() if x.startswith("refused")]:
        raise Failed(f"gpu-yield {refused[0]}")
    return f"mined on after {min(first.values()):.0f} s; in use: {used or 'none'}"


# --- programs that take the place of others, started by the cases


def stand_in(work: str, program: str, *args: str) -> int:
    """A package program: it answers a question at once, or forks a child, waits for it
    and has changed nothing."""
    work, name = Path(work), Path(program).name
    setup = json.loads((work / "stand-in.json").read_text())
    verb = next((word for word in args if not word.startswith("-")), "")
    asks = {"-s", "--simulate", "-d"} & set(args)
    works = not asks and verb not in ("update", "search", "autoclean")

    def note(**entry):
        with open(work / "stand-in.log", "a") as log:
            log.write(json.dumps({"pid": os.getpid()} | entry) + "\n")

    def stop(*_):
        kill(child)
        os.waitpid(child, 0)
        note(ended=time.time())
        os._exit(128 + signal.SIGTERM)

    entry = {"name": name, "args": args, "time": time.time(), "pids": []}
    if not works:
        note(**entry)
        if "search" in args and name == "aptitude":
            print("stand-in" if setup["pending"] else "", end="\n" * setup["pending"])
            return 0 if setup["pending"] else 1
        return 0
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    child = os.fork()
    if not child:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        if setup["closes"]:
            os.closerange(0, 1024)
        time.sleep(setup["seconds"])
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    note(**entry | {"pids": [os.getpid(), child]})
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    os.waitpid(child, 0)
    note(ended=time.time())
    return 0


def reap(work: str) -> int:
    """As root: kills every process of a copy of an upgrade script. They all have the
    mount namespace in which the gate is mounted, whatever else has become of them, and
    nobody else has it. Exit status 1 if there was none."""
    place = f" {gate_place(work)} ".encode()
    status = 1
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if place in (folder / "mountinfo").read_bytes():
                kill(int(folder.name))
                status = 0
    return status


def gate(work: str, *words: str) -> int:
    """sudo in a copy of an upgrade script."""
    global WORK
    WORK = Path(work)
    if may_sudo(list(words)):
        os.execv(WORK / "gate/sudo", ["sudo", *words])
    with (WORK / "refused.log").open("a") as log:
        log.write(" ".join(words) + "\n")
    return 1


def llm(work: str, gpu_job: str) -> int:
    """The LLM's start: like the real one it runs through gpu-job, but does not wait."""
    asked = time.time()
    env = os.environ | {"GPU_JOB_NOWAIT": "1"}
    code = subprocess.call([gpu_job, "true"], env=env)
    p = cards.Paths()
    reserved = sum(cards.counts(p, hold) for hold in cards.holds(p, "maintenance"))
    entry = {"time": asked, "gpu_job": code, "reserved": reserved}
    with (Path(work) / "llm.log").open("a") as log:
        log.write(json.dumps(entry) + "\n")
    return 0


def writer(file: str, lock: str) -> int:
    with contextlib.ExitStack() as held:
        if lock:
            fcntl.flock(held.enter_context(open(lock, "rb")), fcntl.LOCK_EX)
        out = held.enter_context(open(file, "w"))
        print("ready", flush=True)
        input()
        out.write("x" * 100000)
    return 0


def holder(cgroup: str, gputest: str, n: str) -> int:
    """A job that uses its card and looks all the time whether a miner is there."""
    both = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    job = subprocess.Popen([gputest, "alloc", "1"], text=True, **both)
    while job.poll() is None:
        if beside := running(Path(cgroup), int(n)):
            job.kill()
            print(f"a miner runs beside it: {name_of(beside[0])}")
            return 1
        time.sleep(0.002)
    card = f"gputest: 1 visible, using {os.environ['CUDA_VISIBLE_DEVICES']}\n"
    if job.returncode == 0:
        print("alone" if card in job.stdout.read() else "it has used another card")
    return job.returncode


def tls(address: str, port: str, name: str) -> int:
    """Fetches something through the forwarder; the certificate has to be the pool's."""
    context = ssl.create_default_context()
    with (
        socket.create_connection((address, int(port)), timeout=20) as raw,
        context.wrap_socket(raw, server_hostname=name) as safe,
    ):
        safe.sendall(
            f"HEAD / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode()
        )
        answer = safe.recv(100)
        cookie = safe.getsockopt(socket.SOL_SOCKET, SO_NETNS_COOKIE, 8)
    print(int.from_bytes(cookie, sys.byteorder), answer)
    return 0 if answer.startswith(b"HTTP/") else 1


HELPERS = {
    "_stand-in": stand_in,
    "_sudo": gate,
    "_reap": reap,
    "_llm": llm,
    "_write": writer,
    "_holder": holder,
    "_tls": tls,
}


# --- the run


def guard() -> None:
    """Starts `undo` beside this run. In a service of the user's manager nothing that ends
    a session ends it, and it is there for as long as our lock is held."""
    # Not wangcoin-...: `uninstall` stops all of those.
    unit = f"--unit=undo-wangcoin-live-{os.getpid()}-{time.time():.0f}"
    options = ("--user", "--quiet", "--collect", "--service-type=exec", unit)
    run("systemd-run", *options, "/usr/bin/python3", "-I", ME, "undo")


def put_back(live: Live) -> bool:
    """What a run has left that was killed. Its lock is ours."""
    say("an earlier run did not get to its end: putting back what it had changed")
    hold_signals(True)
    live.earlier = True
    good = live.cleanup(final=True)
    live.earlier = False
    hold_signals(False)
    return good


def why_not(live: Live, test: Case) -> str | None:
    """Why a case is not even begun."""
    if live.real and not test.real:
        return "only for the fake miner"
    if test.agreed and not live.agreed:
        return "it ends or deletes what may be somebody's: give --agreed"
    if test.alerts and not live.alerts:
        return "gpu-yield sends the owner an alert in it: give --alerts"
    return live.nightly_near(test.longest * 60)


def run_cases(live: Live, tests: list[tuple[str, Case]], ready=False) -> int:
    """Runs them one after the other and writes down the results after each."""
    global WATCH
    stamp = datetime.fromtimestamp(time.time(), UTC).strftime("%Y%m%dT%H%M%SZ")
    file = LOCAL / f"live-results/{stamp}.json"
    rows = []

    def note(name, result, why, seconds):
        row = {"case": name, "result": result, "why": why, "seconds": round(seconds)}
        rows.append(row | {"figures": live.figures})
        head = {"time": stamp, "profile": live.profile}
        head["driver"] = cards.driver_version(live.p)
        write(file, json.dumps(head | {"cases": rows}, indent=1, default=str) + "\n")
        print(f"{result} {name}  {why}".rstrip(), flush=True)

    status = 0
    try:
        try:
            if not ready:
                live.begin()
            for name, test in tests:
                if not ready and (why := live.strangers()):
                    raise Refused(why)
                print(f"---- {name}: {test.about}", flush=True)
                result, why, live.figures = "FAIL", "", {}
                begin = time.monotonic()
                try:
                    if not ready:
                        if why := why_not(live, test):
                            raise Skipped(why)
                        WATCH = live.look
                    signal.alarm(test.longest * 60)
                    if not ready and test.idle != live.idle:
                        live.arm(test.idle)
                    why = test.test(live) or ""
                    result = "PASS"
                except Skipped as error:
                    result, why = "SKIP", str(error)
                except Failed as error:
                    why = str(error)
                    with contextlib.suppress(Exception):
                        if WATCH and (who := live.foreign()):
                            result, why = "SKIP", f"{who}; and then: {why}"
                except Stopped as error:
                    why = f"stopped by {signal.Signals(error.args[0]).name}"
                    raise
                except Exception as error:
                    why = f"{type(error).__name__}: {error}"
                    live.figures["traceback"] = traceback.format_exc()
                finally:
                    hold_signals(True)
                    signal.alarm(0)
                    WATCH = None
                    good = live.cleanup(final=ready)
                    if not good:
                        result, why = "FAIL", f"{why}; not everything could be undone"
                    status = status or int(result == "FAIL")
                    note(name, result, why, time.monotonic() - begin)
                if not good:
                    raise Refused("so the cases after it would say nothing")
                hold_signals(False)
        finally:
            hold_signals(True)
    except Exception as error:
        say(f"ended: {type(error).__name__}: {error}")
        status = 1
    except Stopped as error:
        status = 128 + error.args[0]
    finally:
        # That of a boot check has been done, unless it failed: then once more.
        if (live.saved or not ready) and not live.cleanup(final=True):
            status = status or 1
    return status or (128 + LATER if LATER else 0)


def main(argv: list[str]) -> int:
    if argv and argv[0] in HELPERS:
        return HELPERS[argv[0]](*argv[1:])
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__
    )
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("list")
    for verb in ("run", "all"):
        one = verbs.add_parser(verb)
        one.add_argument("--profile", default="fake")
        one.add_argument("--alerts", action="store_true")
        one.add_argument("--agreed", action="store_true")
        if verb == "run":
            one.add_argument("cases", nargs="+", metavar="CASE", choices=CASES)
        else:
            one.add_argument("--skip", action="append", default=[], choices=CASES)
    verbs.add_parser("boot").add_argument("when", choices=("prepare", "check"))
    verbs.add_parser("undo")
    args = parser.parse_args(argv)
    if args.verb == "list":
        for name, one in CASES.items():
            more = "" if one.idle == IDLE else f" ({IDLE_S // 60} min)"
            print(f"{name:16} {one.about}{more}")
        return 0

    try:
        return start(args)
    except (Refused, Failed, OSError) as error:
        say(f"not started: {error}")
        return 2
    except Stopped as error:
        return 128 + error.args[0]


def locked(file, seconds: float) -> bool:
    """A guardian with nothing to do holds the lock for a moment."""
    end = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.1)


def start(args) -> int:
    if os.geteuid() == 0:
        raise Refused("run it as yourself; it uses sudo where it needs to")
    WORK.mkdir(parents=True, exist_ok=True)
    with (WORK / "lock").open("w") as lock:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
            signal.signal(number, on_signal)
        if args.verb == "undo":
            fcntl.flock(lock, fcntl.LOCK_EX)  # had once a run has ended, however
            if not saved_file().exists():
                return 0
        elif not locked(lock, 5):
            raise Refused("another run, or the cleanup after one, is going on")
        if root("true", ok=None).returncode:
            raise Refused("sudo asks for a password: it has to work without")
        live = Live(getattr(args, "profile", "fake"))
        live.alerts = getattr(args, "alerts", False)
        live.agreed = getattr(args, "agreed", False)
        if saved_file().exists():
            live.saved = json.loads(saved_file().read_text())
            if "boot" in live.saved:
                if args.verb != "boot" or args.when != "check":
                    raise Refused("`boot prepare` waits for its `boot check`")
                guard()
                live.boot = live.saved.pop("boot")
                live.save()  # from now on `undo` may put all back
                check = Case(boot_check, "what a reboot has left", 30)
                return run_cases(live, [("boot", check)], ready=True)
            if not put_back(live):
                return 2
            if args.verb == "undo":
                return 0
        if args.verb == "boot" and args.when == "check":
            raise Refused("there was no `boot prepare`")
        live.refuse_unless_fit()
        live.accept_profile()
        if args.verb == "boot":
            return boot_prepare(live)
        names = (
            [x for x in CASES if x not in args.skip]
            if args.verb == "all"
            else args.cases
        )
        tests = [(name, CASES[name]) for name in names]
        near = [live.nightly_near(test.longest * 60) for _, test in tests]
        if tests and all(near):
            raise Refused(near[0])
        guard()
        return run_cases(live, tests)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
