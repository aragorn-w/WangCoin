"""The live test script, without a live system: `sudo`, systemd, the driver and the
controller are played by System. No case is run against this host."""

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import BOOT, uuid

from wangcoin.controller import read_decision

FILE = Path(__file__).resolve().parents[1] / "live/live.py"
spec = importlib.util.spec_from_file_location("live", FILE)
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)

PLANNED = """sandbox hostile-pair clocks evict-1 evict-4 gpu-job whisper llm comfy-image
comfy-video comfy-edit wolf upgrade nightly controller survivors late install-race
no-scope no-registration wolf-dead residue-evict unkillable races net-restart""".split()
ORDER = [0, 1, 2, 3]
FOUR = 1_799_985_600  # 4:00 AM UTC on the day of the tests' clock
# kill_ours() must reach neither a real run nor another run of these tests.
MARK = f"WANGCOIN_UNIT_TEST_{os.getpid()}"


class Clock:
    """Time that passes only in sleep(), so no test waits. The controller looks every
    three seconds, as the real one does."""

    def __init__(self, system):
        self.now, self.system, self.ticked = 1000.0, system, 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1_800_000_000 + self.now

    def sleep(self, seconds):
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, max(self.ticked + 3, self.now + 0.001))
            if self.now >= self.ticked + 3:
                self.ticked = self.now
                self.system.tick()


class System:
    """A host with the controller running. Commands act on temporary files."""

    def __init__(self, host):
        self.host, self.p = host, host.paths
        self.calls, self.units = [], {"wangcoin.service": "inactive"}
        self.at_boot = set()  # the enabled units
        self.clock = Clock(self)
        self.exits = {}  # arguments of gputest -> exit status, output
        self.output = {}  # minor -> what its unit wrote last
        self.idle = {}  # minor -> seconds left before a miner starts
        self.done = {}  # minor -> the last test
        self.next_pid = 100
        self.refuse = {}  # word in a command -> (status, stderr)
        self.fuser = ""
        self.mines, self.doing, self.why = True, "waiting", "why"
        self.cgroup = "/user.slice/user-1.slice/session-81.scope"  # of every process
        self.apps = []  # minor and pid of those that compute on a GPU

    # what the controller does

    def tick(self):
        p = self.p
        if self.units["wangcoin.service"] != "active":
            return
        if not (p.state / "enabled").exists():
            return
        live_test = (p.state / "live-test").exists()
        file = p.state / "money/decision.json"
        decision = read_decision(file, self.clock.time(), live_test)
        cards = {}
        for n in ORDER:
            if n in decision.tests and decision.tests[n][0] != self.done.get(n, [0])[0]:
                self.stop(n)
                number, args = decision.tests[n]
                status, self.output[n] = self.exits.get(args, (0, f"ran {args}\n"))
                self.done[n] = (number, status)
            wanted = decision.profile and (
                decision.cards is None or n in decision.cards
            )
            if not wanted or not self.mines:
                self.stop(n)
            elif not self.pids(n):
                self.start(n)
            doing = "mining" if self.pids(n) else self.doing
            row = {"doing": doing, "why": self.why, "idle_s": 0, "profile": None}
            cards[str(n)] = row
            if n in self.done:
                number, status = self.done[n]
                cards[str(n)]["test"] = {"id": number, "exit": status}
        text = json.dumps({"time": self.clock.time(), "cards": cards})
        (p.state / "state/status.json").write_text(text)

    def folder(self, n):
        return f"/wangcoin.slice/{live.cards.miner_unit(n)}"

    def pids(self, n):
        file = self.p.cgroup / self.folder(n).lstrip("/") / "cgroup.procs"
        return file.read_text().split() if file.exists() else []

    def start(self, n):
        self.next_pid += 1
        folder = self.host.cgroup(self.folder(n), True)
        (folder / "cgroup.procs").write_text(f"{self.next_pid}\n")

    def stop(self, n):
        folder = self.host.cgroup(self.folder(n), False)
        (folder / "cgroup.procs").write_text("")

    # what commands do

    def run(self, *argv, seconds=60, ok=(0,), text=None, **options):
        words = [str(word) for word in argv]
        if words[0] == "sudo":
            assert tuple(words[:4]) == live.SUDO and int(words[4]) < seconds
            words = words[5:]
        assert "sudo" not in words
        self.calls.append(" ".join(words))
        for word, (code, why) in self.refuse.items():
            if word in self.calls[-1]:
                status, out, err = code, "", why
                break
        else:
            status, out, err = self.answer(words, text)
        if ok is not None and status not in ok:
            raise live.Failed(f"{words[0]} ended with {status}: {err}")
        return SimpleNamespace(returncode=status, stdout=out, stderr=err)

    def answer(self, words, text):
        name = Path(words[0]).name
        if name in ("touch", "rm", "mv", "rmdir", "mkdir"):
            subprocess.run(words, check=True)
        elif name == "sh":
            assert words[2] == live.PLACE
            Path(words[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(words[-1]).write_text(text)
        elif name == "wangcoin-start":
            self.at_boot |= {"wangcoin.service", "wangcoin-market.timer"}
            self.units |= dict.fromkeys(self.at_boot, "active")
        elif name == "systemctl":
            return self.systemctl([word for word in words[1:] if word[:1] != "-"])
        elif name == "pkill" or "_reap" in words:
            return 1, "", ""  # there was none
        elif name == "fuser":
            return (0 if self.fuser else 1), self.fuser, ""
        elif name == "journalctl":
            found = [w for w in words if w.startswith("_SYSTEMD_UNIT=")]
            assert not found or "--namespace=+wangcoin" in words
            n = int(re.search(r"@(\d)", found[0])[1]) if found else None
            return 0, self.output.get(n, ""), ""
        elif name == "nvidia-smi":
            rows = []
            if "memory" in words[1]:
                rows = [f"{uuid('cdab'[n])}, 24000, 24576" for n in ORDER]
            elif "compute-apps" in words[1]:
                rows = [f"{uuid('cdab'[n])}, {pid}" for n, pid in self.apps]
            return 0, "\n".join(rows), ""
        return 0, "", ""

    def systemctl(self, words):
        verb, *units = words
        if verb == "stop" and any("-net@" in unit for unit in units):
            return 5, "", "not loaded"
        if verb == "stop" and any("live" in unit for unit in units):
            left = [x for x in units if not list(live.UNITS.glob(x.replace("@*", "@")))]
            if left:  # systemd stops the others and then says this
                return 5, "", f"Unit {left[0]} not loaded."
        for unit in units:
            if verb in ("start", "restart"):
                self.units[unit] = "active"
            elif verb in ("stop", "kill"):
                self.units[unit] = "inactive"
                if unit == "wangcoin.service":
                    [self.stop(n) for n in ORDER]
        if verb == "enable":
            self.at_boot |= set(units)
        elif verb == "disable":
            self.at_boot -= set(units)
        elif verb == "is-enabled":
            return (0 if units[0] in self.at_boot else 1), "", ""
        state = self.units.get(units[-1], "inactive") if units else ""
        if verb == "is-active":
            return (0 if state == "active" else 3), f"{state}\n", ""
        if verb == "show" and "ActiveState" in units:
            return 0, f"{state}\n", ""
        return 0, "", ""

    def called(self, start):
        return [call for call in self.calls if call.startswith(start)]


@pytest.fixture(autouse=True)
def no_real_sudo(tmp_path_factory, monkeypatch):
    """A test that reaches for sudo fails, instead of doing something as root."""
    folder = tmp_path_factory.mktemp("no-sudo")
    live.write(folder / "sudo", f"#!/bin/sh\necho $* >>{folder}/calls\nexit 1\n", 0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    yield
    assert os.listdir(folder) == ["sudo"], (folder / "calls").read_text()


@pytest.fixture
def system(host, tmp_path, monkeypatch):
    system = System(host)
    local = tmp_path / "local"
    (local / "live-work").mkdir(parents=True)
    home = tmp_path / "home"
    (home / "claims").mkdir(parents=True)
    for name in ("run.lock", "gpu-admission.lock"):
        (home / name).touch()
    content = {
        "user": "somebody",
        "claims": str(home / "claims"),
        "pause": str(home / "pause"),
        "gpu_yield": str(home / "bin/gpu-yield"),
        "install_locks": [str(home / "run.lock"), str(home / "gpu-admission.lock")],
    }
    (local / "host.json").write_text(json.dumps(content))
    (local / "live-ok").touch()
    # The clock begins at 8:16 AM, and the nightly upgrade was over at 4:06.
    (home / "last-complete").write_text(f"{FOUR} {FOUR + 400}\n")
    monkeypatch.setattr(live, "host_zone", lambda: UTC)
    (tmp_path / "etc/payout").mkdir(parents=True)
    (tmp_path / "etc/host.json").write_text(json.dumps({"alert": live.QUIET}))
    monkeypatch.setattr(live, "ETC", tmp_path / "etc")
    opt = tmp_path / "opt"
    (opt / "profiles/fake").mkdir(parents=True)
    (opt / "profiles/fake/argv").touch()
    monkeypatch.setattr(live, "LOCAL", local)
    monkeypatch.setattr(live, "WORK", local / "live-work")
    monkeypatch.setattr(live, "OPT", opt)
    monkeypatch.setattr(live, "UNITS", tmp_path / "units")
    monkeypatch.setattr(live, "run", system.run)
    monkeypatch.setattr(live, "time", system.clock)
    monkeypatch.setattr(live.cards, "Paths", lambda: host.paths)
    monkeypatch.setattr(live, "own_address", lambda: "8.8.8.8")
    monkeypatch.setattr(live, "cgroup_of", lambda pid: system.cgroup)
    miners = lambda _, n: [int(pid) for pid in system.pids(n)]  # noqa: E731
    monkeypatch.setattr(live, "running", miners)
    monkeypatch.setattr(live, "HOLD", False)
    monkeypatch.setattr(live, "LATER", None)
    monkeypatch.setattr(live, "MARK", MARK)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "user"))
    system.local, system.home = local, home
    return system


def results(system):
    (file,) = (system.local / "live-results").iterdir()
    return {row["case"]: row for row in json.loads(file.read_text())["cases"]}


# --- the command line


def test_list_names_every_planned_case(capsys):
    assert live.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == PLANNED


@pytest.mark.parametrize("words", [[], ["run"], ["run", "nothing"], ["boot"], ["x"]])
def test_wrong_words_run_nothing(words, system):
    with pytest.raises(SystemExit) as stopped:
        live.main(words)
    assert stopped.value.code == 2 and system.calls == []


# --- when it does not start


def refused(system, capsys, *words):
    before = sorted(system.p.state.rglob("*"))
    status = live.main(["run", *(words or ["evict-1"])])
    assert status == 2
    assert sorted(system.p.state.rglob("*")) == before
    changing = ("touch", "rm", "sh ", "systemctl start", "systemctl stop")
    assert not [call for call in system.calls if call.startswith(changing)]
    return capsys.readouterr().err


def test_somebody_has_to_attend(system, capsys):
    (system.local / "live-ok").unlink()
    assert "live-ok" in refused(system, capsys)


def test_an_attendance_of_yesterday_does_not_count(system, capsys, monkeypatch):
    day = time.time() - 86400
    os.utime(system.local / "live-ok", (day, day))
    monkeypatch.setattr(live, "time", time)
    assert "live-ok" in refused(system, capsys)


def test_not_installed(system, capsys):
    for file in (system.p.state / "cards").iterdir():
        file.unlink()
    (system.p.state / "cards").rmdir()
    assert "not installed" in refused(system, capsys)


def test_without_sudo(system, capsys):
    system.refuse["true"] = (1, "a password is required")
    assert "sudo" in refused(system, capsys)


def test_as_root(system, capsys, monkeypatch):
    monkeypatch.setattr(live.os, "geteuid", lambda: 0)
    assert "sudo" in refused(system, capsys)


@pytest.mark.parametrize(
    "unit", ["x.service", "run-u81.scope", "{}@{}".format("x", "y.service"), ""]
)
def test_where_its_jobs_would_be_registered_with_it(system, capsys, unit):
    system.cgroup = f"/user.slice/{unit}"
    assert "terminal" in refused(system, capsys)


def test_a_stranger_on_a_gpu(system, capsys):
    system.fuser = "4242"
    assert "uses a GPU" in refused(system, capsys)


def test_nobody_can_tell_who_uses_the_gpus(system, capsys):
    system.refuse["fuser"] = (1, "Cannot stat file")
    assert "cannot tell" in refused(system, capsys)


def test_our_own_miners_are_no_strangers(system, monkeypatch):
    system.fuser = "4242"
    monkeypatch.setattr(live, "cgroup_of", lambda pid: system.folder(2))
    assert live.Live().strangers() is None


@pytest.mark.parametrize("kind", ["cgroup", "sticky"])
def test_a_registration_that_counts(system, capsys, kind):
    system.host.cgroup("/system.slice/x.scope", True)
    system.host.hold(2, kind)
    assert "card 2" in refused(system, capsys)


def test_the_registration_of_an_ended_job_does_not_matter(system):
    system.host.cgroup("/system.slice/x.scope", False)
    system.host.hold(2)
    assert live.Live().strangers() is None


def test_a_card_lock_that_somebody_holds(system, capsys):
    with system.host.locked(system.p.state / "cards/1", shared=True):
        assert "card 1" in refused(system, capsys)


def test_a_lock_of_the_gpu_jobs(system, capsys):
    with system.host.locked(system.home / "run.lock", shared=True):
        assert "run.lock" in refused(system, capsys)


def test_a_lock_file_that_does_not_exist_yet(system):
    (system.home / "gpu-admission.lock").unlink()
    assert live.Live().strangers() is None


def test_a_gpu_claim(system, capsys):
    (system.home / "claims/wolf").write_text(f"{BOOT}\n")
    assert "wolf" in refused(system, capsys)


def test_a_package_transaction(system, capsys, monkeypatch):
    monkeypatch.setattr(live.cards, "dpkg_busy", lambda p: p == system.p)
    assert "package transaction" in refused(system, capsys)


def test_a_card_that_the_driver_does_not_list(system, capsys):
    (system.p.state / "cards/7").touch()
    assert "card 7" in refused(system, capsys)


def test_announced_gpu_work(system, capsys):
    (system.home / "pause").touch()
    assert "announced" in refused(system, capsys)


def test_alerts_that_would_wake_the_owner(system, capsys, monkeypatch):
    for command in (
        '["/usr/bin/env", "host-alert"]',
        '["/x/bin/host-alert", "x"]',
        '["/usr/bin/logger", "--server", "x"]',
    ):
        (live.ETC / "host.json").write_text(f'{{"alert": {command}}}')
        assert "may reach the owner" in refused(system, capsys, "evict-1")
    patch_case(monkeypatch, "evict-1", lambda run: None)
    assert live.main(["run", "--alerts", "evict-1"]) == 0


def test_a_profile_that_is_not_installed(system, capsys):
    assert "not installed" in refused(system, capsys, "--profile", "x", "evict-1")


# --- the nightly upgrade


@pytest.mark.parametrize(
    "hour, mark, minutes, fits",
    [
        (2, 0, 59, True),
        (2, 0, 61, False),  # it would end after 3:00
        (2, 399, 61, False),  # of last night
        (0.5, 0, 149, True),
        (4.01, 0, 1, False),  # it is running, or has failed
        (12, 0, 1, False),
        (12, -1, 1, False),  # one that somebody started, and that ended, before four
        (12, 60, 60, True),
        (12, 9 * 3600, 60, False),  # a mark from the future
        (23, 60, 239, True),
        (23, 60, 241, False),  # until the next one
    ],
)
def test_no_case_may_last_into_the_nightly_upgrade(system, hour, mark, minutes, fits):
    system.clock.now = FOUR + (hour - 4) * 3600 - 1_800_000_000
    ended = FOUR + mark - (86400 if hour < 4 else 0)
    (system.home / "last-complete").write_text(f"{ended - 90} {ended}\n")
    why = live.Live().nightly_near(minutes * 60)
    assert (why is None) == fits, why


@pytest.mark.parametrize("text", [None, "", "x y\n", "5\n"])
def test_a_mark_that_cannot_be_read_is_none(system, text):
    file = system.home / "last-complete"
    file.unlink() if text is None else file.write_text(text)
    assert "not finished" in live.Live().nightly_near(60)


def test_a_nightly_upgrade_that_goes_on(system):
    with system.host.locked(system.home / "run.lock"):
        assert "not finished" in live.Live().nightly_near(60)


def test_the_zone_is_that_of_the_host(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")  # cron does not look at ours
    time.tzset()
    try:
        there = subprocess.run(["env", "-u", "TZ", "date", "+%z"], capture_output=True)
        now = live.datetime.now(live.host_zone())
        assert now.strftime("%z") == there.stdout.decode().strip()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_nothing_begins_shortly_before_the_nightly_upgrade(system, capsys):
    system.clock.now = FOUR + 86400 - 1000 - 1_800_000_000
    assert "4:00" in refused(system, capsys)


def test_only_the_cases_run_that_end_before_the_nightly_upgrade(system, monkeypatch):
    system.clock.now = FOUR + 86400 - 7200 - 1_800_000_000
    ran = []
    for name, minutes in (("evict-1", 70), ("evict-4", 20)):
        patch_case(
            monkeypatch, name, lambda run, n=name: ran.append(n), longest=minutes
        )
    assert live.main(["run", "evict-1", "evict-4"]) == 0
    assert ran == ["evict-4"] and results(system)["evict-1"]["result"] == "SKIP"


def test_a_case_that_takes_too_long_ends_the_run(system, monkeypatch):
    before, ran = tree(system), []

    def test(run):
        live.signal.setitimer(signal.ITIMER_REAL, 0.05)  # sooner than its minutes
        time.sleep(5)

    patch_case(monkeypatch, "evict-1", test)
    patch_case(monkeypatch, "evict-4", lambda run: ran.append(1))
    assert live.main(["run", "evict-1", "evict-4"]) == 128 + signal.SIGALRM
    assert ran == [] and tree(system) == before
    assert "SIGALRM" in results(system)["evict-1"]["why"]


def test_the_clock_of_a_case_is_set_and_stopped(system, monkeypatch):
    left = []
    monkeypatch.setattr(live.signal, "alarm", left.append)
    patch_case(monkeypatch, "evict-1", lambda run: None, longest=7)
    assert live.main(["run", "evict-1"]) == 0 and left == [420, 0]


# --- a real profile


def decided(system, **changes):
    until = system.clock.time() + 3600
    content = {"profile": "real", "cards": [0], "until": until, "why": ""} | changes
    (system.p.state / "money/decision.json").write_text(json.dumps(content))
    (live.OPT / "profiles/real").mkdir()
    (live.OPT / "profiles/real/argv").touch()


@pytest.mark.parametrize(
    "changes",
    [{"until": 1_800_000_999}, {"profile": "other"}, {"profile": None}],
)
def test_a_real_profile_that_may_not_run_now(system, capsys, changes):
    decided(system, **changes)
    error = refused(system, capsys, "--profile", "real", "evict-1")
    assert "market job" in error


@pytest.mark.parametrize(
    "newer, ends", [({"cards": [1]}, True), ({"profile": None}, False)]
)
def test_the_last_word_of_the_market_job_counts(system, monkeypatch, newer, ends):
    """It decides once more between the first look and the moment it is stopped."""
    decided(system, cards=[0])
    real, old = system.answer, live.time.time() + 100

    def answer(words, text):
        if words == ["systemctl", "stop", live.MARKET]:
            system.answer = real
            file = system.p.state / "money/decision.json"
            content = json.loads(file.read_text()) | {"until": old} | newer
            file.write_text(json.dumps(content))
        return real(words, text)

    system.answer = answer
    ran = []
    patch_case(monkeypatch, "evict-1", lambda run: ran.append((run.allowed, run.limit)))
    status = live.main(["run", "--profile", "real", "evict-1"])
    assert (status, ran) == ((0, [({1}, old)]) if ends else (1, []))
    assert not (system.p.state / "live-test").exists()


def test_a_real_profile_mines_only_on_the_cards_it_may(system):
    decided(system)
    run = live.Live("real")
    run.accept_profile()
    run.begin()
    assert set(run.mine(0)) == {0}
    with pytest.raises(live.Skipped, match="card"):
        run.mine(0, 1)


def test_a_real_profile_mines_no_longer_than_it_may(system):
    until = system.clock.time() + 300
    decided(system, cards=None, until=until)
    run = live.Live("real")
    run.accept_profile()
    run.begin()
    run.mine(0)
    file = system.p.state / "money/decision.json"
    assert json.loads(file.read_text())["until"] <= until
    system.clock.sleep(280)
    with pytest.raises(live.Failed, match="may not be mined any longer"):
        run.mine(0)


def test_a_real_profile_mines_for_30_minutes_at_most(system):
    decided(system, cards=None)
    run = live.Live("real")
    run.accept_profile()
    run.begin()
    run.mine(0)
    begun = system.clock.time()
    system.clock.sleep(600)
    run.mine(0)
    file = system.p.state / "money/decision.json"
    assert json.loads(file.read_text())["until"] <= begun + 1800
    system.clock.sleep(1200)
    assert not system.pids(0)  # although nobody has stopped it
    with pytest.raises(live.Failed, match="may not be mined any longer"):
        run.mine(0)


def test_a_case_for_the_fake_miner_only(system, monkeypatch, capsys):
    decided(system, cards=None)
    monkeypatch.setattr(live, "OWN_TESTS_ONLY", {"races"}, raising=False)
    assert live.main(["run", "--profile", "real", "races"]) == 0
    assert "SKIP" in capsys.readouterr().out


@pytest.mark.parametrize("enabled", [True, False])
def test_after_a_real_profile_the_market_job_looks_at_once(
    system, monkeypatch, enabled
):
    decided(system, cards=None)
    flag = system.p.state / "enabled"
    if enabled:
        flag.touch()
    patch_case(monkeypatch, "evict-1", lambda run: run.mine(0) and None)
    real, seen = system.answer, []

    def answer(words, text):
        if words[:2] == ["systemctl", "start"] and words[-1] == live.MARKET:
            # both are conditions of its unit
            seen.append((flag.exists(), (system.p.state / "live-test").exists()))
        return real(words, text)

    system.answer = answer
    assert live.main(["run", "--profile", "real", "evict-1"]) == 0
    assert seen == [(True, False)] and flag.exists() == enabled


# --- begin and cleanup


def patch_case(monkeypatch, name, test, **changes):
    case = live.CASES[name]._replace(test=test, **changes)
    monkeypatch.setitem(live.CASES, name, case)


def tree(system):
    state = system.p.state
    return {
        str(path.relative_to(state)): path.read_text() if path.is_file() else ""
        for path in sorted(state.rglob("*"))
        if path.name != "status.json"
    }


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("end", ["pass", "fail", "skip", "bug", "stopped"])
def test_the_host_is_left_as_it_was(system, monkeypatch, enabled, end):
    p = system.p.state
    both = ("wangcoin.service", "wangcoin-market.timer")
    if enabled:
        (p / "enabled").touch()
        system.units |= dict.fromkeys(both, "active")
        system.at_boot = set(both)
        (p / "money/decision.json").write_text("the market job's\n")
        (p / "money/own-addresses").write_text("9.9.9.9\n")
    before = tree(system)

    def test(run):
        assert (p / "live-test").exists() and (p / "enabled").exists()
        assert (live.UNITS / "wangcoin.service.d/live-test.conf").exists()
        assert (p / "money/own-addresses").read_text() == "8.8.8.8\n"
        run.mine()
        what = {"fail": live.Failed("x"), "skip": live.Skipped("x"), "bug": KeyError()}
        if end in what:
            raise what[end]
        if end == "stopped":
            os.kill(os.getpid(), signal.SIGINT)

    patch_case(monkeypatch, "evict-1", test)
    status = live.main(["run", "evict-1", "evict-4"][: 2 if end != "stopped" else 3])
    assert status == {"pass": 0, "skip": 0, "stopped": 130}.get(end, 1)
    assert tree(system) == before
    assert not any(live.UNITS.rglob("*.conf"))
    state = "active" if enabled else "inactive"
    assert [system.units.get(unit, "inactive") for unit in both] == [state] * 2
    assert system.at_boot == (set(both) if enabled else set())
    assert [system.pids(n) for n in ORDER] == [[]] * 4
    result = results(system)
    assert set(result) == {"evict-1"}  # nothing runs after Ctrl-C
    want = {"pass": "PASS", "skip": "SKIP"}.get(end, "FAIL")
    assert result["evict-1"]["result"] == want


def test_a_case_that_cannot_be_undone_has_not_passed(system, monkeypatch):
    def fails(run):
        raise live.Failed("x")

    ran = []
    patch_case(monkeypatch, "evict-1", lambda run: "fine")
    patch_case(monkeypatch, "evict-4", lambda run: ran.append(1))
    monkeypatch.setattr(live.Live, "thaw", fails)
    assert live.main(["run", "evict-1", "evict-4"]) == 1
    result = results(system)["evict-1"]
    assert result["result"] == "FAIL" and "undone" in result["why"] and ran == []


def test_the_age_of_the_files_is_restored(system, monkeypatch):
    file = system.p.state / "money/own-addresses"
    file.write_text("9.9.9.9\n")
    os.utime(file, (1000, 1000))
    patch_case(monkeypatch, "evict-1", lambda run: None)
    live.main(["run", "evict-1"])
    assert file.read_text() == "9.9.9.9\n" and file.stat().st_mtime == 1000


@pytest.mark.parametrize("beside", [None, "process 7 uses a GPU"])
def test_gpu_settings_that_were_changed_are_put_back(
    system, monkeypatch, capsys, beside
):
    """Unless somebody has begun to work: then it may be that one's setting."""
    now = [["GPU-a", "Disabled", "350.00"], ["GPU-b", "Enabled", "390.00"]]
    monkeypatch.setattr(
        live.Live,
        "strangers",
        lambda run: beside if run.saved.get("settings") else None,
    )

    def smi(run, what, *fields):
        assert (what, *fields) == ("gpu", *live.SETTINGS)
        return [list(row) for row in now]

    def test(run):
        run.note_settings()
        now[1][1:] = "Disabled", "300.00"

    monkeypatch.setattr(live.Live, "smi", smi)
    patch_case(monkeypatch, "evict-1", test)
    live.main(["run", "evict-1"])
    if beside:
        assert "look at GPU-b" in capsys.readouterr().err
        return
    assert system.called("nvidia-smi") == [
        "nvidia-smi -i GPU-b -pm 1",
        "nvidia-smi -i GPU-b -pl 390.00",
    ]


def test_after_a_killed_run_gpu_settings_are_only_named(system, monkeypatch, capsys):
    """Somebody may have changed them since."""
    now = [["GPU-a", "Disabled", "350.00"], ["GPU-b", "Enabled", "390.00"]]
    monkeypatch.setattr(live.Live, "smi", lambda *_: [list(row) for row in now])
    run = live.Live()
    run.note_settings()
    now[1][2], run.earlier = "300.00", True
    now.reverse()
    run.restore_settings()
    said = capsys.readouterr().err
    assert "GPU-b" in said and "300.00" in said and "GPU-a" not in said
    assert not system.called("nvidia-smi") and not run.saved["settings"]


def test_settings_are_kept_while_a_probe_may_still_change_them(system, monkeypatch):
    monkeypatch.setattr(live.Live, "smi", lambda *_: [["GPU-a", "Disabled", "350"]])
    run = live.Live()
    run.note_settings()
    system.start(2)
    with pytest.raises(live.Failed, match="still runs"):
        run.restore_settings()
    assert run.saved["settings"]
    system.stop(2)
    run.restore_settings()
    assert not run.saved["settings"]


@pytest.mark.parametrize("verdict", ["0.0 clean", "600.10 failed"])
def test_a_new_verdict_of_the_memory_test_is_kept(system, monkeypatch, verdict):
    record = system.p.state / "state/residue/2"
    record.write_text("GPU-x 600.10 clean\n")

    def test(run):
        run.make_record_old(2)
        assert record.read_text() == f"{run.cards[2]} 0.0 clean\n"
        if "failed" in verdict:
            record.write_text(f"GPU-x {verdict}\n")

    patch_case(monkeypatch, "evict-1", test)
    assert live.main(["run", "evict-1"]) == 0
    kept = "GPU-x 600.10 clean\n" if verdict[0] == "0" else f"GPU-x {verdict}\n"
    assert record.read_text() == kept


def test_cleanup_removes_the_units_of_a_case(system, monkeypatch, capsys):
    name = live.LATE_START.format("")
    patch_case(monkeypatch, "evict-1", lambda run: run.add_unit(name, "x"))
    assert live.main(["run", "evict-1"]) == 0
    assert "CLEANUP" not in capsys.readouterr().err
    assert not list(live.UNITS.iterdir())


def test_a_unit_is_removed_again_if_systemd_could_not_be_told(system, monkeypatch):
    run = live.Live()
    run.begin()
    run.add_unit(live.LLM_STAND_IN, "x")
    system.refuse["daemon-reload"] = (1, "no")
    with pytest.raises(live.Failed):
        run.remove_units()
    del system.refuse["daemon-reload"]
    count = len(system.called("systemctl daemon-reload"))
    run.remove_units()
    assert len(system.called("systemctl daemon-reload")) == count + 1
    assert run.saved["units"] == [] and not list(live.UNITS.glob("*.service"))


def test_wolf_is_cleaned_up_again_if_it_failed(system, monkeypatch):
    done = []

    def wolf_down():
        done.append(1)
        if len(done) == 1:
            raise live.Failed("x")

    monkeypatch.setattr(live, "wolf_down", wolf_down)
    run = live.Live()
    run.break_wolf()
    file = live.wolf_drop_in()
    assert "ExecStopPost=/bin/false" in file.read_text()
    with pytest.raises(live.Failed):
        run.free_wolf()
    run.free_wolf()
    run.free_wolf()
    assert len(done) == 2 and not file.parent.exists()


def test_wolf_stays_noted_until_its_cards_are_free(system, monkeypatch):
    monkeypatch.setattr(live, "wolf_down", lambda: None)
    run = live.Live()
    run.break_wolf()
    hold = system.host.hold(3, "sticky", "wolf")
    with pytest.raises(live.Failed, match="card 3"):
        run.free_wolf()
    assert run.saved["wolf"]
    hold.unlink()
    run.free_wolf()
    assert not run.saved["wolf"]


def test_wolf_is_not_cleaned_up_under_somebody(system, monkeypatch):
    monkeypatch.setattr(live, "wolf_down", lambda: pytest.fail("it was"))
    run = live.Live()
    run.break_wolf()
    monkeypatch.setattr(live.Service, "stopped", lambda service: False)
    with pytest.raises(live.Failed, match="stream-stop"):
        run.free_wolf()
    # Its next stop is a normal one again.
    assert run.saved["wolf"] and not live.wolf_drop_in().exists()


@pytest.mark.parametrize("state", ["gone", "untried", "there"])
def test_an_uninstalled_wangcoin_is_installed_again(system, monkeypatch, state):
    run = live.Live()
    run.begin()
    did = []
    monkeypatch.setattr(live, "installer", lambda action: did.append(action))
    run.save(uninstalled=True)
    if state == "gone":
        (system.p.state / "cards").rename(system.p.state / "gone")
        real = did.append
        monkeypatch.setattr(
            live,
            "installer",
            lambda action: (
                real(action)
                or (system.p.state / "gone").rename(system.p.state / "cards")
            ),
        )
    elif state == "untried":  # `install` was interrupted
        (system.p.state / "untried").touch()
    run.install_again()
    run.install_again()
    assert did == ([] if state == "there" else ["install"])
    assert run.saved["uninstalled"] is False and len(run.cards) == 4


def test_live_test_goes_last_and_comes_first(system, monkeypatch):
    patch_case(monkeypatch, "evict-1", lambda run: None)
    live.main(["run", "evict-1"])
    changing = ("touch", "rm", "sh ", "systemctl")
    changes = [call for call in system.calls if call.startswith(changing)]
    changes = [call for call in changes if "is-" not in call]
    assert changes[0].startswith("touch") and changes[0].endswith("/live-test")
    assert changes[1] == "systemctl stop wangcoin-market.service"
    assert changes[-1].startswith("rm") and changes[-1].endswith("/live-test")


def test_cleanup_goes_on_after_a_step_that_failed(system, monkeypatch, capsys):
    before = tree(system)
    ran = []
    patch_case(monkeypatch, "evict-1", lambda run: None)
    system.refuse["pkill"] = (3, "no")
    monkeypatch.setattr(live.Live, "remove_units", lambda run: ran.append(1))
    assert live.main(["run", "evict-1"]) == 1
    assert "not everything is undone" in capsys.readouterr().err and len(ran) == 2
    # Nobody mines, and the market job stays off, until all is as it was.
    assert (system.p.state / "live-test").exists() and live.saved_file().exists()
    assert system.units["wangcoin.service"] == "inactive"
    system.refuse.clear()
    assert live.main(["run", "evict-1"]) == 0  # the next run undoes the rest first
    assert tree(system) == before and not live.saved_file().exists()


def test_if_the_timer_cannot_be_started_the_controller_is_not_either(
    system, monkeypatch
):
    (system.p.state / "enabled").touch()
    system.units["wangcoin.service"] = system.units["wangcoin-market.timer"] = "active"

    def test(run):
        system.refuse["start wangcoin-market.timer"] = (1, "no")

    patch_case(monkeypatch, "evict-1", test)
    assert live.main(["run", "evict-1"]) == 1
    assert system.units["wangcoin.service"] == "inactive"
    assert (system.p.state / "live-test").exists()


def test_the_market_job_has_stopped_before_its_files_are_saved(system, monkeypatch):
    file = system.p.state / "money/decision.json"
    file.write_text("old\n")
    real = system.answer

    def answer(words, text):
        if words == ["systemctl", "stop", live.MARKET]:
            assert (system.p.state / "live-test").exists()
            file.write_text("written at the last moment\n")
        return real(words, text)

    system.answer = answer
    patch_case(monkeypatch, "evict-1", lambda run: None)
    live.main(["run", "evict-1"])
    assert file.read_text() == "written at the last moment\n"


def test_what_the_market_job_writes_after_the_test_is_kept(system, monkeypatch):
    """The run is killed while the market job looks at the first payout."""
    decided(system, cards=None)
    file = system.p.state / "money/decision.json"
    real, copy = system.answer, []

    def answer(words, text):
        if words[:2] == ["systemctl", "start"] and words[-1] == live.MARKET:
            file.write_text("new\n")
            copy.append(live.saved_file().read_text())  # what a kill -9 would leave
        return real(words, text)

    system.answer = answer
    patch_case(monkeypatch, "evict-1", lambda run: None)
    assert live.main(["run", "--profile", "real", "evict-1"]) == 0
    live.saved_file().write_text(copy[0])
    (system.local / "live-ok").unlink()
    assert live.main(["run", "evict-1"]) == 2  # it cleans up all the same
    assert file.read_text() == "new\n" and not live.saved_file().exists()


def test_gpu_settings_are_put_back_after_the_last_probe(system, monkeypatch):
    done = []
    for name in ("stop_mining", "restore_files", "restore_settings"):
        real = getattr(live.Live, name)

        def step(run, real=real, name=name):
            done.append(name)
            real(run)

        step.__name__ = name
        monkeypatch.setattr(live.Live, name, step)
    patch_case(monkeypatch, "evict-1", lambda run: None)
    assert live.main(["run", "evict-1"]) == 0
    case, end = ["stop_mining"], ["stop_mining", "restore_files"]
    assert done == [*case, "restore_settings", *end, "restore_settings"]


def test_without_the_old_decision_the_controller_is_not_started(system, monkeypatch):
    patch_case(monkeypatch, "evict-1", lambda run: None)
    (system.p.state / "enabled").touch()
    (system.p.state / "money/decision.json").write_text("the market job's\n")
    system.units["wangcoin.service"] = "active"

    def test(run):
        system.refuse["decision.json"] = (1, "the disk is full")

    patch_case(monkeypatch, "evict-1", test)
    assert live.main(["run", "evict-1"]) == 1
    assert system.units["wangcoin.service"] == "inactive"
    assert (system.p.state / "live-test").exists()


def test_a_second_ctrl_c_does_not_stop_the_cleanup(system, monkeypatch):
    patch_case(monkeypatch, "evict-1", lambda run: os.kill(os.getpid(), signal.SIGINT))
    real = system.answer

    def impatient(words, text):
        if words[:3] == ["systemctl", "stop", "wangcoin.service"]:
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
        return real(words, text)

    system.answer = impatient
    assert live.main(["run", "evict-1"]) == 130
    assert not (system.p.state / "live-test").exists()


@pytest.mark.parametrize("fault", [False, True])
def test_a_cleanup_that_nobody_can_read_is_done_all_the_same(
    system, monkeypatch, fault
):
    """A tool that kills a command after some time takes its output away as well."""
    before, ran = tree(system), []

    def test(run):
        reader, writer = os.pipe()
        os.close(reader)
        monkeypatch.setattr(sys, "stderr", open(writer, "w", buffering=1))
        os.kill(os.getpid(), signal.SIGTERM)

    def settle(run):
        os.kill(os.getpid(), signal.SIGTERM)
        if fault:
            raise live.Failed("x")

    patch_case(monkeypatch, "evict-1", test)
    monkeypatch.setattr(live.Live, "settle", settle)
    real = live.Live.restore_files
    monkeypatch.setattr(
        live.Live, "restore_files", lambda run: ran.append(1) or real(run)
    )
    assert live.main(["run", "evict-1"]) == 143 and ran == [1]
    if not fault:
        assert tree(system) == before
    monkeypatch.undo()


def test_ctrl_c_during_the_cleanup_of_a_case_ends_the_run_after_it(system, monkeypatch):
    ran = []
    patch_case(monkeypatch, "evict-1", lambda run: ran.append(1))
    patch_case(monkeypatch, "evict-4", lambda run: ran.append(4))
    real = live.Live.kill_ours

    def kill_ours(run):
        os.kill(os.getpid(), signal.SIGTERM)
        real(run)

    monkeypatch.setattr(live.Live, "kill_ours", kill_ours)
    assert live.main(["run", "evict-1", "evict-4"]) == 143
    assert ran == [1] and not (system.p.state / "live-test").exists()


def test_a_run_that_was_killed_is_cleaned_up_by_the_next(system, monkeypatch, capsys):
    before = tree(system)
    first = live.Live()
    first.begin()
    first.mine()
    assert tree(system) != before
    (system.local / "live-ok").unlink()  # and nothing new is started today
    assert live.main(["run", "evict-1"]) == 2
    assert tree(system) == before


def test_a_run_after_a_killed_one_asks_for_its_own_address(system, monkeypatch):
    live.Live().begin()  # and is killed
    monkeypatch.setattr(live, "own_address", lambda: "8.8.4.4")
    file, seen = system.p.state / "money/own-addresses", []
    patch_case(monkeypatch, "evict-1", lambda run: seen.append(file.read_text()))
    assert live.main(["run", "evict-1"]) == 0 and seen == ["8.8.4.4\n"]


def in_a_child(work) -> int:
    """Forks, does the work in the child and returns its pid."""
    pid = os.fork()
    if pid:
        return pid
    status = 70
    try:
        os.closerange(3, 1024)  # other people's pipes and locks among them
        sys.stdout = sys.stderr = open(1, "w", buffering=1, closefd=False)
        status = work()
    finally:
        os._exit(status or 0)


def wait_for_the_waiter(lock) -> None:
    """Until somebody waits for this lock file."""
    end, inode = time.monotonic() + 20, f":{lock.stat().st_ino} "
    while not any(
        "->" in line and inode in line
        for line in Path("/proc/locks").read_text().splitlines()
    ):
        assert time.monotonic() < end
        time.sleep(0.05)


def test_a_run_that_is_killed_is_undone_without_a_person(system, monkeypatch, tmp_path):
    """The guardian is a process of its own; systemd-run starts it before anything on
    the host is changed. It waits until the lock of the run is free."""
    before, real, said = tree(system), system.answer, tmp_path / "said"

    def guard(words):
        os.setsid()
        with said.open("w") as out:
            os.dup2(out.fileno(), 1)
        status = live.main(words[words.index(str(live.ME)) + 1 :])
        print(f"status {status}")

    def answer(words, text):
        if words[0] == "systemd-run":
            assert tree(system) == before
            in_a_child(lambda: guard(words))
            return 0, "", ""
        return real(words, text)

    def test(run):
        run.mine()
        run.add_unit(live.LLM_STAND_IN, "x")
        wait_for_the_waiter(system.local / "live-work/lock")
        assert not said.read_text()
        os.kill(os.getpid(), signal.SIGKILL)

    system.answer = answer
    patch_case(monkeypatch, "evict-1", test)
    child = in_a_child(lambda: live.main(["run", "evict-1"]))
    assert os.waitpid(child, 0)[1] == signal.SIGKILL
    end = time.monotonic() + 20
    while "status" not in said.read_text():
        assert time.monotonic() < end, said.read_text()
        time.sleep(0.05)
    assert "status 0" in said.read_text() and "putting back" in said.read_text()
    assert tree(system) == before and not live.saved_file().exists()
    assert not list(live.UNITS.glob("*.service"))


def test_each_run_has_a_guardian_of_its_own(system, monkeypatch):
    patch_case(monkeypatch, "evict-1", lambda run: None)
    for _ in range(2):
        assert live.main(["run", "evict-1"]) == 0
        system.clock.now += 1
    calls = system.called("systemd-run --user ")
    assert len(calls) == len(set(calls)) == 2
    assert all(call.endswith(f"{live.ME} undo") for call in calls)
    assert not any(
        "--unit=wangcoin" in call for call in calls
    )  # `uninstall` stops those
    first = next(i for i, call in enumerate(system.calls) if "live-test" in call)
    assert system.calls.index(calls[0]) < first


def test_without_a_guardian_nothing_is_changed(system, monkeypatch, capsys):
    system.refuse["systemd-run"] = (1, "no bus")
    assert "no bus" in refused(system, capsys)


def test_undo_with_nothing_to_undo(system):
    before = tree(system)
    assert live.main(["undo"]) == 0
    assert tree(system) == before and system.calls == []


def test_undo_waits_for_the_end_of_a_run(system):
    lock = system.local / "live-work/lock"
    lock.touch()
    with system.host.locked(lock):
        child = in_a_child(lambda: live.main(["undo"]))
        wait_for_the_waiter(lock)
        assert os.waitpid(child, os.WNOHANG) == (0, 0)
    assert os.waitpid(child, 0)[1] == 0


def test_undo_leaves_a_prepared_reboot_alone(system, capsys):
    assert live.main(["boot", "prepare"]) == 0
    before = tree(system)
    assert live.main(["undo"]) == 2
    assert "boot check" in capsys.readouterr().err and tree(system) == before


def test_undo_says_what_it_could_not_do(system, monkeypatch, capsys):
    live.Live().begin()  # and is killed
    system.refuse["pkill"] = (3, "no")
    assert live.main(["undo"]) == 2
    assert "not everything is undone" in capsys.readouterr().err
    system.refuse.clear()
    assert live.main(["undo"]) == 0 and not live.saved_file().exists()


def test_undo_is_the_cleanup_of_an_earlier_run(system, monkeypatch):
    seen, real = [], live.Live.stop_services

    def stop_services(run):
        seen.append(run.earlier)
        real(run)

    monkeypatch.setattr(live.Live, "stop_services", stop_services)
    live.Live().begin()  # and is killed
    assert live.main(["undo"]) == 0
    live.Live().begin()  # so is this one, and the next run comes before the guardian
    patch_case(monkeypatch, "evict-1", lambda run: None)
    assert live.main(["run", "evict-1"]) == 0
    assert seen == [True, True, False, False]


def test_a_guardian_that_just_ends_is_no_other_run(system, monkeypatch):
    """It gets the lock at the end of a run, and lets it go at once."""
    lock = system.local / "live-work/lock"
    monkeypatch.setattr(live, "time", time)
    monkeypatch.setattr(live, "host_zone", lambda: UTC)
    monkeypatch.setattr(live.Live, "nightly_near", lambda run, seconds: "no")
    holder = subprocess.Popen(["flock", lock, "sleep", "0.6"])
    time.sleep(0.2)
    assert live.main(["run", "evict-1"]) == 2 and system.calls  # it came further
    assert holder.wait() == 0


def test_two_runs_at_once(system, capsys):
    lock = system.local / "live-work/lock"
    lock.touch()
    with system.host.locked(lock):
        assert live.main(["run", "evict-1"]) == 2
    assert "another" in capsys.readouterr().err and system.calls == []


def test_a_stranger_who_comes_between_two_cases_ends_the_run(system, monkeypatch):
    def test(run):
        system.fuser = "4242"

    ran = []
    patch_case(monkeypatch, "evict-1", test)
    patch_case(monkeypatch, "evict-4", lambda run: ran.append(1))
    assert live.main(["run", "evict-1", "evict-4"]) == 1
    assert ran == [] and not (system.p.state / "live-test").exists()


@pytest.fixture
def others(system, monkeypatch):
    """Processes on GPUs: `sleep` with or without our mark."""
    children = []

    def start(ours):
        env = dict(os.environ) | ({MARK: "1"} if ours else {})
        children.append(subprocess.Popen(["sleep", "60"], env=env))
        cmdline = Path(f"/proc/{children[-1].pid}/cmdline")
        while not cmdline.read_bytes():  # it is just becoming `sleep`
            time.sleep(0.01)
        return children[-1].pid

    yield start
    for child in children:
        child.kill()
        child.wait()


def reserve(system, n, pid, name="gpu-yield-1.scope"):
    """A registration as gpu-yield makes it for a job in a scope of its own."""
    target = f"/user.slice/{name}"
    folder = system.host.cgroup(target, bool(pid))
    (folder / "cgroup.procs").write_text(f"{pid}\n" if pid else "")
    return system.host.hold(n, target=target)


@pytest.mark.parametrize("how", ["process", "registration", "maintenance", "sticky"])
def test_work_of_others_during_a_case_ends_it(system, monkeypatch, others, how):
    before = tree(system)

    def test(run):
        run.mine()
        if how == "process":
            system.apps.append((3, others(False)))
        elif how == "sticky":
            system.host.hold(3, "sticky", "somebody")
        else:
            reserve(system, 3 if how == "registration" else how, others(False))
        begin = system.clock.now
        try:
            live.wait_until(lambda: False, 60, "it")
        finally:
            assert system.clock.now - begin < 5

    ran = []
    patch_case(monkeypatch, "evict-1", test)
    patch_case(monkeypatch, "evict-4", lambda run: ran.append(1))
    live.main(["run", "evict-1", "evict-4"])
    row = results(system)["evict-1"]
    assert row["result"] == "SKIP", row
    assert ("uses a GPU" if how == "process" else "is reserved") in row["why"]
    left = {name: x for name, x in tree(system).items() if "holds/" not in name}
    assert left == {name: x for name, x in before.items() if "holds/" not in name}
    assert not system.pids(0) and live.WATCH is None
    # A registration is seen before the next case as well, and ends the run.
    assert ran == ([1] if how == "process" else [])


def test_our_own_work_does_not_end_a_case(system, monkeypatch, others):
    def test(run):
        run.mine()
        ours = others(True)
        system.apps += [(0, ours), (1, 2**22 + 5)]  # and one that has just ended
        reserve(system, 0, ours)
        reserve(system, 1, None, "gpu-yield-2.scope")
        live.wait_until(lambda: True, 1, "it")
        system.clock.sleep(10)
        assert run.foreign() is None

    patch_case(monkeypatch, "evict-1", test)
    assert live.main(["run", "evict-1"]) == 0
    assert results(system)["evict-1"]["result"] == "PASS"


@pytest.mark.parametrize(
    "saved, group, ours",
    [
        ({}, "/wangcoin.slice/x", True),
        ({}, "/system.slice/wangcoin.service", True),
        ({}, "/system.slice/llama-server.service", False),
        ({"started": {"llm": {}}}, "/system.slice/llama-server.service", True),
        ({"started": {"llm": {}}}, "/user.slice/app.slice/other.service", False),
        ({"units": [live.LLM_STAND_IN]}, f"/system.slice/{live.LLM_STAND_IN}", True),
        ({}, "", True),  # it has ended
    ],
)
def test_whose_a_process_is(system, others, saved, group, ours):
    run = live.Live()
    run.saved, system.cgroup = saved, group
    assert run.is_ours(others(False)) == ours


@pytest.mark.parametrize(
    "saved, said, ours",
    [
        ({"started": {"wolf": {}}}, "/x wolf", True),
        ({"wolf": True}, "/WolfPulseAudio ", True),
        ({"wolf": True}, "/WolfMinecraft_1 ", False),  # a player's
        ({"wolf": True}, "/werewolf wolfram", False),
        ({"wolf": True}, "", False),  # docker does not answer
        ({"started": {"llm": {}}}, "/x wolf", False),
    ],
)
def test_wolf_works_in_containers(system, monkeypatch, others, saved, said, ours):
    """On whatever card: whether that is the right one is for the case to say."""
    run = live.Live()
    run.saved, system.cgroup = saved, "/wolfgames.slice/docker-1a2b.scope"
    real = system.answer

    def answer(words, text):
        if words[0] == "docker":
            assert words[1] == "inspect" and words[-1] == "1a2b"
            return (0 if said else 1), f"{said}\n", ""
        return real(words, text)

    system.answer = answer
    assert run.is_ours(others(False)) == ours


def test_whose_a_process_is_that_we_may_not_ask(system, monkeypatch):
    """Of another user's process only the mounts can be read."""
    shown = Path("/proc/1/mountinfo").read_text()
    assert not live.Live().is_ours(1)
    place = shown.split()[4]  # as if the gate of a copy were there
    monkeypatch.setattr(live, "gate_place", lambda work: place)
    assert live.Live().is_ours(1)


def test_a_process_that_is_ending_is_nobodys(system):
    """It has no memory any more, but the driver may still list it."""
    child = subprocess.Popen(["true"])
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    assert live.Live().is_ours(child.pid)
    child.wait()


@pytest.mark.parametrize(
    "saved, target, ours",
    [
        ({}, "wolf", False),
        ({"wolf": True}, "wolf", True),
        ({"started": {"wolf": {}}}, "wolf", True),
        ({}, "no-scope-1-2", False),
        ({"no_scope": True}, "no-scope-1-2", True),
        ({"no_scope": True}, "no-scope-3-4", False),
        ({"no_scope": True, "wolf": True}, "wangcoin-pause-x", False),
    ],
)
def test_whose_a_lasting_registration_is(system, saved, target, ours):
    run = live.Live()
    run.saved = saved
    live.no_scope_name().write_text("no-scope-1-2")
    system.host.hold(1, "sticky", target)
    assert (run.foreign() is None) == ours


@pytest.mark.parametrize("goes_on", [True, False])
def test_a_registration_without_a_process_to_be_seen(system, goes_on):
    """They are in a folder below, or the last one ended a moment ago."""
    run = live.Live()
    reserve(system, 1, None)
    system.host.cgroup("/user.slice/gpu-yield-1.scope", goes_on)
    (hold,) = live.cards.holds(run.p, "1")
    assert run.is_our_hold(hold) != goes_on


@pytest.mark.parametrize("noted", [True, False])
def test_only_our_own_lasting_registration_is_released(system, noted):
    run = live.Live()
    run.save(no_scope=True)
    if noted:  # else the run was killed before its job got that far
        live.no_scope_name().write_text("no-scope-1-2")
    holds = {
        target: system.host.hold(1, "sticky", target)
        for target in ("no-scope-1-2", "wangcoin-pause-x", "no-scope-3-4")
    }
    del run.cards[1]  # the driver has just been loaded again and does not name it

    def answer(words, text, real=system.answer):
        if "--release" in words:
            holds[words[-1]].unlink()
        return real(words, text)

    if noted:  # gpu-yield has not done it
        with pytest.raises(live.Failed, match="still reserved"):
            run.restore_state()
        assert run.saved["no_scope"]
        system.calls.clear()
    system.answer = answer
    run.restore_state()
    released = [f"{run.gpu_yield} --release no-scope-1-2"]
    assert system.called(str(run.gpu_yield)) == (released if noted else [])
    assert not run.saved["no_scope"]


def test_the_name_is_noted_before_the_registration(system, monkeypatch):
    """gpu-yield asks busctl for a scope and calls the registration as it would be."""
    live.no_scope_name().write_text("of an earlier run")
    asked = (
        "call org.x StartTransientUnit ssa(sv)a(sa(sv)) gpu-yield-81-0a1b.scope fail 3"
    )
    seen = []

    def job(*_, env, **__):
        assert not live.no_scope_name().exists() and run.saved["no_scope"]
        done = subprocess.run(["busctl", "--user", *asked.split()], env=env)
        seen.append((done.returncode, live.no_scope_name().read_text()))
        raise live.Failed("enough")

    run = live.Live()
    monkeypatch.setattr(run, "mine", lambda *_: None)
    monkeypatch.setattr(run, "job", job)
    with pytest.raises(live.Failed, match="enough"):
        live.no_scope(run)
    assert seen == [(1, "no-scope-81-0a1b")]


def test_without_an_installation_there_are_no_registrations(system):
    run = live.Live()
    run.saved = {"uninstalled": True}
    system.p.state.rename(system.p.state.with_name("kept"))
    assert run.foreign() is None
    run.saved = {}
    assert "reserved" in run.foreign()


def test_a_copy_does_not_meet_our_look_at_the_gpus(system):
    """It would take our nvidia-smi for a user of the GPUs, and defer its packages."""
    run = live.Live()
    run.copy = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))
    assert run.foreign() is None and not system.called("nvidia-smi")
    system.host.hold(1, "sticky", "x")
    assert "card 1" in run.foreign()
    run.copy.process.poll = lambda: 0
    at_work = {"pid": 1, "name": "dpkg", "args": [], "pids": [os.getpid()]}
    file = live.write(live.WORK / "stand-in.log", json.dumps(at_work) + "\n")
    system.host.paths.state.joinpath("holds/1").rename(system.home / "holds")
    system.p.state.joinpath("holds/1").mkdir()
    assert run.foreign() is None and not system.called("nvidia-smi")
    file.write_text("")  # now nothing that it has started is left either
    assert run.foreign() is None and system.called("nvidia-smi")


def test_a_case_that_failed_beside_other_people_says_nothing(
    system, monkeypatch, others
):
    def test(run):
        system.apps.append((3, others(False)))
        raise live.Failed("too slow")

    patch_case(monkeypatch, "evict-1", test)
    live.main(["run", "evict-1"])
    row = results(system)["evict-1"]
    assert row["result"] == "SKIP" and "too slow" in row["why"]


def test_nobody_is_looked_for_during_a_cleanup(system, monkeypatch, others):
    done = []

    def step(run):
        live.wait_until(lambda: system.clock.now > run.look_at + 5, 60, "it")
        done.append(live.WATCH)

    def test(run):
        system.apps.append((3, others(False)))
        run.tidy()
        assert live.WATCH == run.look
        run.look()

    monkeypatch.setattr(live.Live, "thaw", step)
    patch_case(monkeypatch, "evict-1", test)
    live.main(["run", "evict-1"])
    assert done == [None] * 3 and results(system)["evict-1"]["result"] == "SKIP"


def test_alone_looks_for_others(system, others):
    run = live.Live()
    system.apps.append((3, others(False)))
    live.WATCH = run.look
    try:
        with pytest.raises(live.Skipped, match="uses a GPU"):
            run.alone([0], os.getpid(), 60)
    finally:
        live.WATCH = None


def test_races_do_not_wait_for_miners_beside_other_people(system, monkeypatch):
    """As long as somebody has the cards, no miner starts, and nobody looked."""

    def test(run):
        system.host.hold(3, "sticky", "somebody")
        begin = system.clock.now
        try:
            live.races(run)
        finally:
            assert system.clock.now - begin < 20

    patch_case(monkeypatch, "races", test)
    live.main(["run", "races"])
    row = results(system)["races"]
    assert row["result"] == "SKIP" and row["why"].startswith("card 3 is reserved"), row


@pytest.mark.parametrize("name", ["late", "install-race"])
def test_the_long_workers_use_the_last_card(system, monkeypatch, name):
    """The first one is where others look first."""

    class Enough(Exception):
        pass

    def job(*_, card, **__):
        raise Enough(card)

    run = live.Live()
    run.job, run.decide = job, lambda **_: None
    monkeypatch.setattr(live, "uninstall", lambda run: None)
    monkeypatch.setattr(live.shutil, "copy", lambda a, b: b)
    with pytest.raises(Enough, match="3"):
        live.CASES[name].test(run)


def test_all_but_the_skipped(system, monkeypatch):
    ran = []
    for name in PLANNED:
        patch_case(monkeypatch, name, lambda run, name=name: ran.append(name))
    more = ("--alerts", "--agreed", "--skip", "llm", "--skip", "wolf")
    assert live.main(["all", *more]) == 0
    assert ran == [name for name in PLANNED if name not in ("llm", "wolf")]


def test_a_case_that_harms_somebody_needs_leave(system, monkeypatch):
    """It sends the owner an alert, or stops what somebody may just have begun to use."""
    ran = []
    for name in PLANNED:
        patch_case(monkeypatch, name, lambda run, name=name: ran.append(name))
    assert live.main(["all"]) == 0
    loud = {"no-scope", "no-registration", "unkillable"}
    those = loud | {"comfy-edit", "wolf", "wolf-dead", "install-race"}
    assert ran == [name for name in PLANNED if name not in those]
    skipped = {n for n, row in results(system).items() if row["result"] == "SKIP"}
    assert skipped == those and all(name in live.__doc__ for name in those)
    assert "--alerts" in results(system)["no-scope"]["why"]
    assert "--agreed" in results(system)["comfy-edit"]["why"]


# --- what the cases share


def test_the_idle_time_of_a_case(system, monkeypatch):
    seen = []

    def test(run):
        file = live.UNITS / "wangcoin.service.d/live-test.conf"
        seen.append(file.read_text() if file.exists() else "")

    patch_case(monkeypatch, "evict-1", test)
    patch_case(monkeypatch, "late", test)
    live.main(["run", "evict-1", "late", "evict-1"])
    short = "[Service]\nEnvironment=WANGCOIN_TEST_IDLE_S=20\n"
    assert seen == [short, "", short]


def test_probe(system):
    run = live.Live()
    run.begin()
    system.exits["cat /home"] = 1, "/home: No such file or directory\n"
    assert run.probe({2: "cat /home"}) == {2: (1, "/home: No such file or directory\n")}
    first = system.done[2][0]
    system.exits["cat /home"] = 0, "/home: readable\n"
    assert run.probe({2: "cat /home", 0: "tamper"}) == {
        2: (0, "/home: readable\n"),
        0: (0, "ran tamper\n"),
    }
    assert system.done[2][0] > first


@pytest.mark.parametrize(
    "why, seconds",
    [("the network of its last run is ending", 140), ("tests whether GPU memory", 920)],
)
def test_a_miner_that_does_not_start(system, why, seconds):
    run = live.Live()
    run.begin()
    system.mines, system.why = False, why
    begin = system.clock.now
    with pytest.raises(live.Failed, match=f"card 1.*{why}"):
        run.mine(1)
    assert system.clock.now - begin == pytest.approx(seconds, abs=5)


def test_a_card_that_is_out_fails_at_once(system):
    run = live.Live()
    run.begin()
    system.mines, system.doing = False, "out"
    begin = system.clock.now
    with pytest.raises(live.Failed, match="card 1 is out: why"):
        run.mine(1)
    assert system.clock.now - begin < 10


def test_what_matters_in_the_output_of_a_probe():
    said = "x, peer 1: failed: no\nx, peer 2: REACHED\nown y: no\nz: failed: no\n"
    assert live.brief(said) == "x, peer 2: REACHED; own y: no"
    assert live.brief("GPU 0, a: refused: b\nGPU 0, c: ACCEPTED, undoing it: d\n") == (
        "GPU 0, c: ACCEPTED, undoing it: d"
    )
    assert live.brief("one\ntwo\n") == "two" and live.brief("") == ""


def test_wait_until(system):
    begin = system.clock.now
    assert live.wait_until(lambda: system.clock.now > begin + 5 and "x", 9, "it") == "x"
    with pytest.raises(live.Failed, match="it: not within 3 s"):
        live.wait_until(lambda: False, 3, "it")


@pytest.fixture
def real(monkeypatch, tmp_path):
    """The real run(), Job and clock, for harmless commands."""
    monkeypatch.setattr(live, "WORK", tmp_path)
    monkeypatch.setattr(live, "MARK", MARK)
    monkeypatch.setattr(live, "HOLD", False)
    monkeypatch.setattr(live, "LATER", None)


def test_run(real):
    assert live.run("sh", "-c", "read a; echo got $a", text="x\n").stdout == "got x\n"
    assert live.run("sh", "-c", "exit 3", ok=(3,)).returncode == 3
    assert live.run("sh", "-c", "exit 3", ok=None).returncode == 3
    with pytest.raises(live.Failed, match="sh ended with 3: why"):
        live.run("sh", "-c", "echo why >&2; exit 3")
    with pytest.raises(live.Failed, match="sleep did not end within 0.2 s"):
        live.run("sleep", "9", seconds=0.2)


def test_run_lets_a_command_finish_when_it_is_stopped(real, tmp_path):
    done = tmp_path / "done"
    old = signal.signal(signal.SIGALRM, live.on_signal)
    signal.setitimer(signal.ITIMER_REAL, 0.2)
    try:
        with pytest.raises(live.Stopped):
            live.run("sh", "-c", f"sleep 0.6; touch {done}")
    finally:
        signal.signal(signal.SIGALRM, old)
    assert done.exists()


def test_job(real):
    job = live.Job("sh", "-c", "echo a=1; sleep 0.3; echo b=2 >&2; exit 5")
    at, rest = job.until("b=", 5)
    assert 0.3 <= at < 3 and rest == "2"
    assert job.end(5) == 5
    with pytest.raises(live.Failed, match="ended with 5.*b=2"):
        job.until("c=", 5)


def test_a_job_gets_a_clean_environment(real, monkeypatch):
    for name in ("CUDA_VISIBLE_DEVICES", "GPU_JOB_LOCK", "GPU_YIELD_TEST"):
        monkeypatch.setenv(name, "x")
    job = live.Job("env", env={"GPU_JOB_NOWAIT": "1"})
    job.end(5)
    found = [line for _, line in job.lines if line.startswith(("CUDA", "GPU"))]
    assert found == ["GPU_JOB_NOWAIT=1"]
    assert f"{MARK}=1" in [line for _, line in job.lines]


def test_kill_ours_reaches_what_outlived_its_launcher(real, tmp_path, monkeypatch):
    monkeypatch.setattr(live, "root", lambda *a, **k: SimpleNamespace(returncode=1))
    pid = tmp_path / "pid"
    stranger = subprocess.Popen(["sleep", "60"])
    job = live.Job("sh", "-c", f"setsid sleep 60 & echo $! > {pid}; exec sleep 60")
    live.wait_until(lambda: pid.exists() and pid.read_text().strip(), 5, "pid")
    job.process.kill()
    live.Live.kill_ours(SimpleNamespace())
    assert not live.alive(int(pid.read_text()))
    assert stranger.poll() is None
    stranger.kill()
    stranger.wait()


def test_kill_ours_goes_on_until_root_finds_nothing_more(system, monkeypatch):
    """Until it has become the user, a copy's processes hide their environment."""
    left = {"pkill": [0, 1, 1], "_reap": [0, 0, 1]}
    monkeypatch.setattr(live, "WORK", Path("/w"))

    def answer(words, text, real=system.answer):
        for name, statuses in left.items():
            if name in words:
                return statuses.pop(0), "", ""
        return real(words, text)

    system.answer = answer
    live.Live().kill_ours()
    assert left == {"pkill": [], "_reap": []}
    pattern = system.called("pkill -KILL -f ")[0].removeprefix("pkill -KILL -f ")
    for line in (
        "sudo -n unshare --mount sh -c x sh /w/package-program /w/gate-program",
        f"/usr/bin/python3 -I {live.ME} _stand-in /w /usr/bin/aptitude",
    ):
        assert re.search(pattern, line), line
    guardian = f"/usr/bin/python3 -I {live.ME} undo"
    for line in (f"vim {live.ME}", "less /w/stand-in.log", system.calls[0], guardian):
        assert not re.search(pattern, line), line


def test_reap_finds_the_processes_of_a_copy_by_their_mounts(tmp_path):
    """Whatever they are called, whoever they are, and wherever systemd has put them."""
    gate = live.write(tmp_path / "gate/sudo", "")
    script = f"mount --bind /usr/bin/env {gate}; echo up; sleep 60 & exec sleep 60"
    inside = subprocess.Popen(
        ["unshare", "-rm", "sh", "-c", script], stdout=subprocess.PIPE, text=True
    )
    assert inside.stdout.readline() == "up\n"
    outside = subprocess.Popen(["sleep", "60"])
    assert helper("_reap", tmp_path).wait(20) == 0
    assert inside.wait(5) == -signal.SIGKILL and inside.stdout.read() == ""
    assert outside.poll() is None
    assert helper("_reap", tmp_path).wait(20) == 1  # nothing was left
    outside.kill()
    outside.wait()


def test_a_subtitle_job_may_clean_up_after_itself(real, tmp_path, monkeypatch):
    monkeypatch.setattr(live, "root", lambda *a, **k: SimpleNamespace(returncode=1))
    scratch = tmp_path / "scratch"
    scratch.touch()
    text = f"#!/usr/bin/env bash\ntrap 'rm {scratch}' EXIT\necho up\nsleep 60 & wait\n"
    job = live.Job(live.write(tmp_path / "whisper-job", text, 0o755))
    job.until("up", 5)
    live.Live.kill_ours(SimpleNamespace())
    assert not scratch.exists() and not live.alive(job.process.pid)


def test_lineage(real):
    job = live.Job("sh", "-c", "sh -c 'sleep 60 & echo $!; wait'; true")
    worker = int(job.until("", 5)[1])
    pids = live.lineage(worker, job.process.pid)
    assert len(pids) == 2 and pids[0] == job.process.pid and worker not in pids
    with pytest.raises(live.Failed):
        live.lineage(os.getpid(), job.process.pid)
    os.killpg(job.process.pid, signal.SIGKILL)


def test_within():
    good = [1.0] * 16 + [5.0] * 14
    assert live.within(good, 2, 5) == "median 1.0 s, worst 5.0 s, 30 times"
    with pytest.raises(live.Failed, match="worst 5.1 s"):
        live.within([*good, 5.1], 2, 5)
    with pytest.raises(live.Failed, match="median 2.1 s"):
        live.within([2.1] * 30, 2, 5)


# --- the test copies of the upgrade scripts

UPGRADE = """#!/usr/bin/env bash
# llama-server.service is stopped first
LLM_UNIT="llama-server.service"
sudo systemctl start "$LLM_UNIT"
sudo aptitude -y full-upgrade
"""
NIGHTLY = """#!/usr/bin/env bash
TG_ENV=telegram
notify_telegram() { send; }
# --- No package transaction while a GPU job runs ---
gpu_state() { :; }
LLM_UNIT="llama-server.service"
trap 'notify_telegram "ok"' EXIT
GU_DPKG_LOCK=/var/lib/dpkg/lock-frontend
under_dpkg_lock() { "$@"; }
echo "[*] gpu-unlock checks"
gpu_unlock_initramfs_check || true
gpu_unlock_boot_check || true

mark_complete() {
    echo "$RUN_START $(date +%s)" > "${RUN_LOCK%/*}/last-complete"
}
# --- AI stack: more ---
claude update
"""


def test_copy_of_systemupgrade():
    text = live.upgrade_copy(UPGRADE)
    assert f'LLM_UNIT="{live.LLM_STAND_IN}"' in text
    assert "llama" not in re.sub("(?m)^#.*", "", text)


def test_copy_of_the_nightly(tmp_path, monkeypatch):
    # That such words are in our own paths is no fault.
    monkeypatch.setattr(live, "WORK", Path("/x/claude/npm"))
    lock = "/x/claude/codex/run.lock"
    text = live.nightly_copy(NIGHTLY, Path(lock))
    assert "claude update" not in text and "TG_ENV" not in text and "send" not in text
    assert "/var/lib/dpkg" not in text and "last-complete" not in text
    assert "gpu_unlock_initramfs_check || true" not in text
    file = tmp_path / "copy"
    text = text.replace("under_dpkg_lock update-initramfs", "echo builds")
    file.write_text(text.replace(lock, str(tmp_path / "run.lock")))
    done = subprocess.run(["bash", file], capture_output=True, text=True)
    assert done.returncode == 0 and "builds" in done.stdout


@pytest.mark.parametrize(
    "old, new",
    [
        ('LLM_UNIT="llama-server.service"', "LLM_UNIT=llama-server"),
        ("sudo aptitude", "systemctl stop llama-server\nsudo aptitude"),
        ("sudo aptitude", "claude-telegram-notify\nsudo aptitude"),
    ],
)
def test_a_script_that_has_changed_is_not_copied(old, new):
    with pytest.raises(live.Failed, match="safe copy"):
        live.upgrade_copy(UPGRADE.replace(old, new))


def test_a_nightly_that_has_changed_is_not_copied(tmp_path):
    for gone in (
        "# --- AI stack",
        "GU_DPKG_LOCK=",
        "gpu_unlock_boot_check || true",
        "last-complete",
    ):
        with pytest.raises(live.Failed, match="safe copy"):
            live.nightly_copy(NIGHTLY.replace(gone, "x"), tmp_path / "run.lock")


# --- the programs that stand in for others


def helper(*words, **options):
    return subprocess.Popen(
        [sys.executable, "-I", FILE, *map(str, words)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **options,
    )


def set_up(tmp_path, **setup):
    setup = {"pending": True, "seconds": 0.5, "closes": False} | setup
    (tmp_path / "stand-in.json").write_text(json.dumps(setup))
    return tmp_path / "stand-in.log"


def test_the_stand_in_answers_whether_something_is_pending(tmp_path):
    for pending, answer in ((True, (0, "stand-in\n")), (False, (1, ""))):
        set_up(tmp_path, pending=pending)
        child = helper("_stand-in", tmp_path, "/usr/bin/aptitude", "search", "~U")
        out = child.communicate()[0]
        assert (child.returncode, out) == answer


def test_a_download_by_the_stand_in_ends_at_once(tmp_path):
    log = set_up(tmp_path, seconds=60)
    words = ("/usr/bin/aptitude", "full-upgrade", "-d", "-y")
    assert helper("_stand-in", tmp_path, *words).wait(10) == 0
    assert [entry["pids"] for entry in live.stand_ins(log)] == [[]]


@pytest.mark.parametrize(
    "words",
    [
        "apt-get -s autoremove",
        "apt-get -s purge x",
        "aptitude search -F %p ~U",
        "aptitude autoclean",
        "aptitude full-upgrade -d -y",
        "aptitude --simulate full-upgrade",
    ],
)
def test_a_question_to_a_package_program_is_answered_at_once(tmp_path, words):
    log = set_up(tmp_path, seconds=60)
    assert helper("_stand-in", tmp_path, *words.split()).wait(10) == 0
    (entry,) = live.stand_ins(log)
    assert entry["pids"] == []


@pytest.mark.parametrize("name", ["aptitude", "dkms"])
def test_an_install_by_the_stand_in_forks_and_waits(tmp_path, name):
    log = set_up(tmp_path)
    words = (f"/usr/bin/{name}", "-y", "full-upgrade")
    assert helper("_stand-in", tmp_path, *words).wait(10) == 0
    (entry,) = live.stand_ins(log)
    assert entry["name"] == name and len(entry["pids"]) == 2
    assert 0.4 < entry["ended"] - entry["time"] < 9
    assert not any(map(live.alive, entry["pids"]))


def test_term_ends_the_stand_in_with_its_child(tmp_path):
    log = set_up(tmp_path, seconds=60)
    child = helper("_stand-in", tmp_path, "aptitude", "full-upgrade")
    deadline = time.monotonic() + 10
    while not log.exists() or not log.read_text().endswith("\n"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    child.terminate()
    assert child.wait(10) == 143
    (entry,) = live.stand_ins(log)
    assert entry["ended"] and not any(map(live.alive, entry["pids"]))


def test_the_child_of_a_killed_stand_in_lives_on_without_descriptors(tmp_path):
    log = set_up(tmp_path, seconds=60, closes=True)
    child = helper("_stand-in", tmp_path, "aptitude", "full-upgrade")
    deadline = time.monotonic() + 10
    while not log.exists() or not log.read_text().endswith("\n"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    (entry,) = live.stand_ins(log)
    pid = entry["pids"][1]
    child.kill()
    child.wait()
    time.sleep(0.2)
    assert "ended" not in live.stand_ins(log)[0]
    assert live.alive(pid) and os.listdir(f"/proc/{pid}/fd") == []
    os.kill(pid, signal.SIGKILL)


YIELD = "/x/bin/gpu-yield --held --cards all --maintenance --"
LOCKED = "python3 -I -c code {lock} 1800"


@pytest.mark.parametrize(
    "words, allowed",
    [
        ("aptitude update", True),
        ("env DEBIAN_FRONTEND=noninteractive aptitude full-upgrade -y", True),
        (f"{YIELD} aptitude -y full-upgrade", True),
        (f"{YIELD} env DEBIAN_FRONTEND=x aptitude full-upgrade", True),
        (f"{YIELD} {LOCKED} dkms autoinstall", True),
        (f"{LOCKED} update-initramfs", True),
        ("env LC_ALL=C apt-get -s autoremove", True),
        ("env LC_ALL=C snap refresh", False),
        ("fuser /dev/nvidia0 /dev/nvidiactl", True),
        (f"-n systemctl stop {live.LLM_STAND_IN}", True),
        (f"systemctl start {live.LLM_STAND_IN}", True),
        (
            "-n systemctl stop --no-block --job-mode=replace-irreversibly "
            + live.cards.miner_unit(1),
            True,
        ),
        ("systemctl stop llama-server.service", False),
        (f"systemctl stop {live.LLM_STAND_IN} docker", False),
        ("systemctl stop", False),
        ("systemctl daemon-reexec", False),
        ("snap refresh", False),
        (f"{YIELD} snap refresh", False),
        (f"{YIELD} {LOCKED} modprobe -r nvidia", False),
        ("python3 -I -c code /var/lib/dpkg/lock 1800 dkms autoinstall", False),
        ("python3 -c code", False),
        ("fuser -k /dev/nvidia0", False),
        ("rm -rf /x", False),
        ("env DEBIAN_FRONTEND=x", False),
        ("env LD_PRELOAD=/x aptitude update", False),
        (f"systemctl start --root=/x {live.LLM_STAND_IN}", False),
        (f"systemctl start -H x {live.LLM_STAND_IN}", False),
        ("python3 -I -c os.system(1) {lock} 1800 dkms autoinstall", False),
        ("python3 -I -c shutil.rmtree(1) {lock} 1800 dkms autoinstall", False),
        ("python3 -I -c run('systemd-run') {lock} 1800 dkms autoinstall", False),
        ("", False),
    ],
)
def test_what_a_copy_may_do_with_sudo(monkeypatch, words, allowed):
    monkeypatch.setattr(live, "WORK", Path("/w"))
    monkeypatch.setattr(live, "WRAPPER", hashlib.sha256(b"code").hexdigest())
    assert live.may_sudo(words.format(lock="/w/dpkg.lock").split()) == allowed


def test_the_gate_before_sudo(tmp_path):
    (tmp_path / "gate").mkdir()
    sudo = live.write(tmp_path / "gate/sudo", "#!/bin/sh\necho sudo $*\n", 0o755)
    child = helper("_sudo", tmp_path, "aptitude", "update")
    assert child.communicate()[0] == "sudo aptitude update\n" and sudo.exists()
    child = helper("_sudo", tmp_path, "snap", "refresh")
    assert "sudo" not in child.communicate()[0] and child.returncode == 1
    assert (tmp_path / "refused.log").read_text() == "snap refresh\n"


@pytest.mark.parametrize("name", ["dpkg", "apt-get"])
def test_no_package_program_can_be_reached_from_a_copy(tmp_path, name):
    program = tmp_path / "package-program"
    live.write(program, "#!/bin/sh\necho stand-in $0 $1\n", 0o755)
    gate = live.write(tmp_path / "gate-program", "#!/bin/sh\necho gate $*\n", 0o755)
    places = [live.write(tmp_path / "gate/sudo", ""), *[tmp_path] * 4]
    script = live.SEALED % " ".join(live.PACKAGE_PROGRAMS)
    if not Path(f"/usr/bin/{name}").exists():
        pytest.skip(f"no {name} here")
    done = subprocess.run(
        ["unshare", "-rm", "sh", "-c", script, "sh", program, gate, *places]
        + ["sh", "-c", f"/usr/bin/{name} --version; {name} --version; sudo x"],
        env={"PATH": "/usr/sbin:/usr/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    lines = [f"stand-in /usr/bin/{name} --version"] * 2 + ["gate x"]
    assert done.stdout.splitlines() == lines


def test_a_copy_cannot_write_what_belongs_to_the_host(tmp_path):
    """The list of installed packages, and the mark of the last nightly upgrade."""
    program = live.write(tmp_path / "package-program", "", 0o755)
    gate = live.write(tmp_path / "gate-program", "", 0o755)
    state = tmp_path / "state"
    mark = live.write(state / "nightly-upgrade/last-complete", "1 2\n")
    # As root there, so nothing but the mounts can refuse it.
    tries = f"""
    grep -c ' /var/lib/dpkg ro,' /proc/self/mountinfo
    echo x >{mark}; mv {program} {mark}; rm -f {mark}
    echo x >{state}/nightly-upgrade/other && echo written
    """
    places = [live.write(tmp_path / "gate/sudo", ""), tmp_path, state, tmp_path, mark]
    script = live.SEALED % " ".join(live.PACKAGE_PROGRAMS)
    done = subprocess.run(
        ["unshare", "-rm", "sh", "-c", script, "sh", program, gate, *places]
        + ["sh", "-c", tries],
        capture_output=True,
        text=True,
    )
    assert done.stdout == "1\nwritten\n", done.stderr
    assert mark.read_text() == "1 2\n"


def test_if_a_program_cannot_be_replaced_the_copy_does_not_run(tmp_path):
    script = live.SEALED % " ".join(live.PACKAGE_PROGRAMS)
    places = [live.write(tmp_path / name, "") for name in ("gate", "sudo")]
    places = [tmp_path / "missing", *places, *[tmp_path] * 4]
    words = ["sh", "-c", script, "sh", *places, "echo", "it runs"]
    done = subprocess.run(["unshare", "-rm", *words], capture_output=True, text=True)
    assert done.returncode != 0 and "it runs" not in done.stdout
    assert "missing" in done.stderr  # mount says which one, so it came that far


def test_a_copy_runs_in_a_sealed_namespace(real, tmp_path, monkeypatch):
    """The whole chain but the change of users, which needs a real root."""
    folder, home = tmp_path / "bin", tmp_path / "home"
    (home / ".local/state").mkdir(parents=True)
    work = home / "work"
    monkeypatch.setattr(live, "WORK", work)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin:/usr/sbin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/nonexistent")
    drop = "while :; do case $1 in -*=*|--init-groups) shift;; --re*) shift 2;; *) break;; esac; done"
    # Not even the real sudo is in there.
    real = live.write(tmp_path / "real", '#!/bin/sh\necho "as root: $*"\n', 0o755)
    inside = f'shift; mount --bind {real} /usr/bin/sudo; exec "$@"'
    text = f"#!/bin/sh\nexec unshare -rm sh -c '{inside}' sh \"$@\"\n"
    live.write(folder / "sudo", text, 0o755)
    live.write(folder / "setpriv", f'#!/bin/bash\n{drop}\nexec "$@"\n', 0o755)
    user = SimpleNamespace(pw_uid=1, pw_gid=1, pw_dir=str(home), pw_name="x")
    monkeypatch.setattr(live.pwd, "getpwuid", lambda _: user)
    script = """#!/bin/bash
    LLM_UNIT="llama-server.service"
    echo "$LLM_UNIT"
    apt-get update; echo "update $?"; /usr/bin/dpkg search; echo "dpkg $?"
    sudo snap refresh; echo "snap $?"
    sudo aptitude update
    touch ~/x 2>/dev/null; echo "home $?"; touch ~/.local/state/x; echo "state $?"
    """.replace("\n    ", "\n")
    live.write(tmp_path / "scripts/systemupgrade", script)
    host = {"install_locks": [str(home / ".local/state/run.lock")]}
    live.write(home / ".local/state/last-complete", "1 2\n")
    run = SimpleNamespace(gpu_yield=tmp_path / "scripts/gpu-yield", host=host)
    setup = {"pending": True, "seconds": 0, "closes": False}
    job, _ = live.start_copy(run, "systemupgrade", setup)
    assert job.end(30) == 0, job.lines
    said = [line for _, line in job.lines]
    good = ["update 0", "dpkg 0", "snap 1", "as root: aptitude update"]
    good += ["home 1", "state 0"]
    assert said == [live.LLM_STAND_IN, *good]
    assert [entry["name"] for entry in live.stand_ins()] == ["apt-get", "dpkg"]
    assert (work / "refused.log").read_text() == "snap refresh\n"


# Beside a copy of a host's own script: programs in the place of those that would look at
# this host, and an installed wangcoin with two cards in /var/lib.
PLAYED = {
    "/usr/bin/sudo": '[ "$1" != -n ] || shift\nexec "$@"',
    "/usr/bin/nvidia-smi": "exit 0",
    "/usr/bin/fuser": "exit 1",
    "/usr/bin/systemctl": "echo inactive",
    "/usr/bin/dpkg-query": """for n in 1 2; do
    echo "installed linux-image-6.8.0-$n-generic"
done""",
}
FAKE_YIELD = """#!/bin/sh
echo "$(date +%s.%N) $*" >>{log}
[ "$1" != --fds ] || exit 0
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


@pytest.fixture
def short_path():
    """No word is in it that must not be in a copy, wherever pytest has its folder."""
    with tempfile.TemporaryDirectory(prefix="live-", dir="/tmp") as folder:
        yield Path(folder)


@pytest.mark.parametrize("name", ["systemupgrade", "nightly-upgrade.sh"])
def test_a_copy_of_the_host_s_own_script(real, short_path, monkeypatch, name):
    """Its package programs may only work once it has reserved the cards: before that,
    the live test would take them for a transaction beside miners. Every path in the real
    home folder is replaced first."""
    bins = Path.home() / ".local/bin"
    helper_file = bins.with_name("lib") / "gpu-yield.sh"
    if not ((bins / name).exists() and helper_file.exists()):
        pytest.skip(f"no {name} here")
    home, folder, lib = (short_path / x for x in ("home", "bin", "varlib"))
    work, state = home / "work", home / ".local/state"
    monkeypatch.setattr(live, "WORK", work)
    for place in (work, state / "nightly-upgrade", state / "gpu-claims"):
        place.mkdir(parents=True)
    (lib / "wangcoin/cards").mkdir(parents=True)
    (lib / "dpkg").mkdir()
    live.write(state / "nightly-upgrade/last-complete", "1 2\n")
    for file in ("cards/0", "cards/1", "sampler"):
        (lib / "wangcoin" / file).touch()
    for file in (bins / name, bins / "gpu-unclaimed", helper_file):
        text = file.read_text().replace(str(Path.home()), str(home))
        live.write(home / file.relative_to(Path.home()), text, 0o755)
    log = work / "yield.log"
    live.write(home / ".local/bin/gpu-yield", FAKE_YIELD.format(log=log), 0o755)

    binds = [f"mount --bind {lib} /var/lib"]
    for path, text in PLAYED.items():
        played = live.write(short_path / "played" / Path(path).name, "", 0o755)
        played.write_text(f"#!/bin/sh\n{text}\n")
        binds.append(f"mount --bind {played} {path}")
    script = live.write(
        short_path / "enter", "\n".join(["set -e", *binds, 'exec "$@"'])
    )
    live.write(
        folder / "sudo", f'#!/bin/sh\nshift\nexec unshare -rm sh {script} "$@"\n', 0o755
    )
    drop = "while :; do case $1 in -*=*|--init-groups) shift;; --re*) shift 2;; *) break;; esac; done"
    live.write(folder / "setpriv", f'#!/bin/bash\n{drop}\nexec "$@"\n', 0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin:/usr/sbin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/nonexistent")
    user = SimpleNamespace(pw_uid=1, pw_gid=1, pw_dir=str(home), pw_name="x")
    monkeypatch.setattr(live.pwd, "getpwuid", lambda _: user)
    host = {"install_locks": [str(state / "nightly-upgrade/run.lock")]}
    run = SimpleNamespace(gpu_yield=home / ".local/bin/gpu-yield", host=host)

    setup = {"pending": True, "seconds": 0.2, "closes": False}
    job, _ = live.start_copy(run, name, setup)
    assert job.end(60) == 0, job.lines
    assert not (work / "refused.log").exists()
    calls = [line.split(" ", 1) for line in log.read_text().splitlines()]
    reserved = min(float(at) for at, what in calls if what.startswith("--fds "))
    programs = live.stand_ins()
    works = [entry for entry in programs if entry["pids"]]
    assert any(map(live.installing, works)) and all(x["time"] > reserved for x in works)
    if name != "systemupgrade":  # it asks about old kernels before that
        assert [x["pids"] for x in programs if "autoremove" in x["args"]] == [[]]


def test_a_copy_of_the_host_s_own_subtitle_job():
    file = Path.home() / ".local/bin/whisper-job"
    if not file.exists():
        pytest.skip("no whisper-job here")
    assert str(live.WORK / "venv") in live.whisper_copy(file.read_text())


def play_sudo(folder, monkeypatch) -> None:
    """sudo in a user namespace of its own, and no change of users."""
    sudo = f'#!/bin/sh\nprintf "%s " "$@" >>{folder}/sudo.log\nshift\nexec unshare -r "$@"\n'
    live.write(folder / "sudo", sudo, 0o755)
    drop = "while :; do case $1 in -*=*|--init-groups) shift;; --re*) shift 2;; *) break;; esac; done"
    live.write(folder / "setpriv", f'#!/bin/bash\n{drop}\nexec "$@"\n', 0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin:/usr/sbin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/nonexistent")


@pytest.mark.parametrize("card_sent", [True, False])
def test_only_our_own_job_cannot_register(real, host, tmp_path, monkeypatch, card_sent):
    """Somebody else's job on the same card at the same moment can."""
    play_sudo(tmp_path / "bin", monkeypatch)
    folder, up, go = host.paths.state / "holds/0", tmp_path / "up", tmp_path / "go"
    uuid = "a" if card_sent else "b"
    text = f"""#!/bin/sh
    [ "$CUDA_VISIBLE_DEVICES" = {uuid} ] || exit 1
    : >{up}
    while [ ! -e {go} ]; do sleep 0.05; done
    touch {folder}/ours 2>/dev/null || exit 76
    "$@"
    """.replace("\n    ", "\n")

    def end(job, seconds, real=live.Job.end):
        live.wait_until(up.exists, 5, "it runs")
        (folder / "somebody's").touch()
        go.touch()
        return real(job, seconds)

    monkeypatch.setattr(live.Job, "end", end)
    ran = []
    run = SimpleNamespace(cards={0: "a", 1: "b"}, p=host.paths, mine=lambda: None)
    run.gpu_job = live.write(tmp_path / "gpu-job", text, 0o755)
    run.job = lambda *words, card: SimpleNamespace(good=lambda _: ran.append(card))
    if card_sent:
        assert live.no_registration(run) == "76" and ran == [0]
        assert os.listdir(folder) == ["somebody's"]
        # A cleanup waits for what is started like this, also while it is still root's.
        said = (tmp_path / "bin/sudo.log").read_text()
        assert said.startswith(" ".join(live.SUDO[1:]) + " ")
    else:
        go.touch()
        up.touch()
        with pytest.raises(live.Failed, match="ended with 1"):
            live.no_registration(run)


def test_a_writer_holds_its_lock_until_it_has_written(tmp_path, host):
    lock, file = tmp_path / "lock", tmp_path / "file"
    lock.touch()
    child = helper("_write", file, lock, stdin=subprocess.PIPE)
    assert child.stdout.readline() == "ready\n"
    assert not live.cards.lock_is_free(lock) and file.read_text() == ""
    child.communicate("go\n")
    assert child.returncode == 0 and file.stat().st_size == 100000
    assert live.cards.lock_is_free(lock)


def test_a_start_that_is_being_refused_is_no_miner(tmp_path, host):
    """flock, or systemd's child that becomes it, is there before the lock is had."""
    folder = host.cgroup("/wangcoin.slice/" + live.cards.miner_unit(1), True)
    flock = subprocess.Popen(["bash", "-c", "exec -a x sleep 60"])
    miner = subprocess.Popen(["sleep", "60"])
    pids = folder / "cgroup.procs"
    names = {flock.pid: "flock", miner.pid: "gputest"}
    for name, there in (("(flock)", []), ("flock", []), ("launch", [flock.pid])):
        names[flock.pid] = name
        pids.write_text(f"{flock.pid}\n")
        assert live.running(host.paths.cgroup, 1, names.get) == there
    names[flock.pid] = "flock"
    pids.write_text(f"{flock.pid}\n{miner.pid}\n")
    assert live.running(host.paths.cgroup, 1, names.get) == [miner.pid]
    pids.unlink()
    assert live.running(host.paths.cgroup, 1, names.get) == []
    for child in (flock, miner):
        child.kill()
        child.wait()


@pytest.mark.parametrize("beside, uses", [(True, "GPU-a"), (False, "GPU-a"), (0, "x")])
def test_a_holder_sees_a_miner_beside_it(host, tmp_path, monkeypatch, beside, uses):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-a")
    folder = host.cgroup("/wangcoin.slice/" + live.cards.miner_unit(1), beside)
    (folder / "cgroup.procs").write_text(f"{os.getpid()}\n" if beside else "")
    # on standard error, as the real one
    text = f"#!/bin/sh\necho 'gputest: 1 visible, using {uses}' >&2\nsleep 0.2\n"
    gputest = live.write(tmp_path / "gputest", text, 0o755)
    child = helper("_holder", host.paths.cgroup, gputest, 1)
    said = child.communicate()[0]
    name = live.name_of(os.getpid())
    good = "alone\n" if uses == "GPU-a" else "it has used another card\n"
    assert (child.returncode, said) == (
        (1, f"a miner runs beside it: {name}\n") if beside else (0, good)
    )


def test_the_worker_script(tmp_path, real, monkeypatch):
    monkeypatch.setattr(live, "root", lambda *a, **k: SimpleNamespace(returncode=1))
    gputest = live.write(tmp_path / "gputest", "#!/bin/sh\necho $*; sleep 60\n", 0o755)
    script, pid = live.worker_script(SimpleNamespace(gputest=gputest), 35, 2, 10)
    job = live.Job(script)
    worker = live.worker_of(job, pid)
    job.until("late 35 2 --hold 10", 5)
    assert live.lineage(worker, job.process.pid) == [job.process.pid]
    live.Live.kill_ours(SimpleNamespace())
    assert not live.alive(worker)


def test_a_worker_that_does_not_start(tmp_path, real):
    job = live.Job("sh", "-c", "echo refused; exit 76")
    with pytest.raises(live.Failed, match="ended with 76: refused"):
        live.worker_of(job, tmp_path / "pid")


def test_the_script_that_holds_all_cards(tmp_path, real):
    library = tmp_path / "gpu-yield.sh"
    library.write_text(
        'gpu_yield_hold() { [ "$*" = "all --wait 10" ] && sleep 0.3; }\n'
    )
    gputest = live.write(
        tmp_path / "gputest", "#!/bin/sh\necho ms=$CUDA_VISIBLE_DEVICES-$2\n", 0o755
    )
    job = live.Job("bash", "-c", live.HOLD_ALL, "sh", library, gputest, "a", "b")
    assert 0.3 <= int(job.until("hold=", 5)[1]) / 1e6 < 3
    job.good(5)
    found = {line for _, line in job.lines if line.startswith("ms=")}
    assert found == {"ms=a-22", "ms=b-22"}


def test_the_llm_stand_in_notes_when_it_was_asked_to_start(tmp_path):
    gpu_job = "#!/bin/sh\n[ $GPU_JOB_NOWAIT = 1 ] && sleep 0.5; exit 3\n"
    begin = time.time()
    child = helper("_llm", tmp_path, live.write(tmp_path / "gpu-job", gpu_job, 0o755))
    assert child.wait(20) == 0
    entry = json.loads((tmp_path / "llm.log").read_text())
    assert entry["gpu_job"] == 3 and begin <= entry["time"] <= time.time() - 0.5


# --- what the cases conclude


MINER_UNIT = (live.REPO / "units/wangcoin-miner@.service").read_text()


def test_the_late_start_is_the_installed_service_without_its_conditions(
    system, monkeypatch
):
    installed = MINER_UNIT
    monkeypatch.setattr(live, "miner_unit_text", lambda: MINER_UNIT)
    assert live.Live().late_start(2) == 0
    text = (live.UNITS / live.LATE_START.format("")).read_text()
    gone = set(installed.splitlines()) - set(text.splitlines())
    new = set(text.splitlines()) - set(installed.splitlines())
    assert {line.partition("=")[0] for line in gone} == {
        "ConditionPathExists",
        "BindsTo",
        "After",
        "BindReadOnlyPaths",
        "Type",
    }
    assert {"BindsTo=wangcoin-net@%i.service", "After=wangcoin-net@%i.service"} < new
    assert not re.search(r"^(Condition|BindsTo=wangcoin\.service)", text, re.M)
    assert "/run/wangcoin/permit" not in text and len(new) == 4
    assert (live.WORK / "permit").read_text() == "test cat /\n"


@pytest.mark.parametrize("code, status, says", [(1, 76, 76), (0, 0, None)])
def test_a_late_start_that_never_ran_says_nothing(
    system, monkeypatch, code, status, says
):
    """systemd gives 0 for a service that never ran, too."""
    monkeypatch.setattr(live, "miner_unit_text", lambda: MINER_UNIT)
    system.refuse["systemctl start wangcoin-live-start"] = (1, "failed")
    real = system.answer

    def answer(words, text):
        if words[:2] == ["systemctl", "show"]:
            return 0, f"ExecMainCode={code}\nExecMainStatus={status}\n", ""
        return real(words, text)

    system.answer = answer
    if says:
        assert live.Live().late_start(2) == says
    else:
        with pytest.raises(live.Failed, match="could not be tried"):
            live.Live().late_start(2)


@pytest.mark.parametrize("held_for, says", [(0, 76), (2, 76), (99, 75)])
def test_a_late_start_waits_for_the_last_child_to_let_the_lock_go(
    system, monkeypatch, held_for, says
):
    """A `sleep` of the subtitle job outlives it for a moment, with the card's lock."""
    monkeypatch.setattr(live, "miner_unit_text", lambda: MINER_UNIT)
    system.refuse["systemctl start wangcoin-live-start"] = (1, "failed")
    codes, real = [75] * held_for + [76], system.answer

    def answer(words, text):
        if words[:2] == ["systemctl", "show"]:
            code = codes.pop(0) if len(codes) > 1 else codes[0]
            return 0, f"ExecMainCode=1\nExecMainStatus={code}\n", ""
        return real(words, text)

    system.answer, begin = answer, system.clock.now
    assert live.Live().late_start(2) == says
    assert system.clock.now - begin < 4


def job_of(seconds, words, card, wrong=False):
    assert words == ("gputest", "alloc", 22)

    def until(start, _):
        assert start == "ms="
        return seconds, "1"

    said = f"gputest: 1 visible, using {'ab'[card - wrong]}"
    find = lambda start: said.startswith(start)  # noqa: E731
    return SimpleNamespace(until=until, good=lambda _: None, find=find)


@pytest.mark.parametrize(
    "fault", [None, "restarted", "other card", "no limit", "too early", "wrong card"]
)
def test_the_gpu_job_case(system, fault):
    """`others go on` has to hold until the job has ended."""
    run = SimpleNamespace(cards={0: "a", 1: "b"}, gputest="gputest", said=[])
    miners = {0: {10}, 1: {20}}
    run.mine = lambda: miners.update({0: {10}, 1: {20}}) or dict(miners)
    run.pids = miners.get
    run.mined_on = lambda: [n for n in miners if miners[n]]

    def job(*words, card=None, before=(), env=None):
        miners[0] = set()
        if card is None or fault == "other card":
            miners[1] = set()

        def good(_):
            if fault == "restarted" and card is not None:
                miners[1] = {21}

        left = [None, None, None, 0]

        def poll():
            if fault == "too early":
                miners[0] = {11}
            return left.pop(0) if len(left) > 1 else 0

        limit = str(40 << 30) if before and fault != "no limit" else "max"
        found = {"ms=": (1, ""), limit: (0, "")}
        if fault != "wrong card":
            found["gputest: 1 visible, using a"] = (0, "")
        return SimpleNamespace(
            until=lambda *_: None,
            good=good,
            find=found.get,
            lines=[(0, limit)],
            process=SimpleNamespace(poll=poll),
        )

    run.job = job
    if fault:
        with pytest.raises(live.Failed):
            live.gpu_job(run)
    else:
        live.gpu_job(run)


def fake_run(times, **more):
    """A Live whose jobs have their memory after these times."""
    times = iter(times)
    return SimpleNamespace(
        **{"real": False, "limit": None, "cards": {0: "a", 1: "b"}, "allowed": None}
        | {"figures": {}, "gputest": "gputest"}
        | {"mine": lambda *minors: {n: {10 + n} for n in minors}}
        | {"job": lambda *words, card: job_of(next(times), words, card)}
        | more
    )


def test_evict(monkeypatch):
    monkeypatch.setattr(live, "alive", lambda pid: False)
    assert "30 times" in live.evict(fake_run([1.9] * 30), [0])
    assert "30 times" in live.evict(fake_run([1.9] * 60), [0, 1])
    with pytest.raises(live.Failed, match="median 2.5 s"):  # one card is always slow
        live.evict(fake_run([0.1, 2.5] * 30), [0, 1])
    with pytest.raises(live.Failed, match="worst 5.5 s"):
        live.evict(fake_run([1] * 29 + [5.5]), [0])
    run = fake_run([1] * 60, job=lambda *words, card: job_of(1, words, card, card == 1))
    with pytest.raises(live.Failed, match="card 1: its job has used another one"):
        live.evict(run, [0, 1])
    monkeypatch.setattr(live, "alive", lambda pid: pid == 11)
    with pytest.raises(live.Failed, match="card 1: the job runs beside the miner"):
        live.evict(fake_run([1] * 60), [0, 1])


def test_evicting_a_real_miner_stops_before_its_30_minutes_are_over(system):
    run = fake_run([1] * 30, real=True, limit=system.clock.time() + 1800)
    run.mine = lambda *_: system.clock.sleep(100) or {0: set()}
    assert "17 times" in live.evict(run, [0])


@pytest.mark.parametrize(
    "changes, fits",
    [
        ({}, True),
        ({"installs": 0}, False),
        ({"starts": 1}, False),
        ({"llm": 40}, False),  # before the install
        ({"llm": 55}, False),  # before its last process ended
        ({"build": 55}, False),
        ({"built": 75}, False),  # the LLM came before the end of a build
        ({"built": None}, False),  # and nobody knows when it ended
        ({"status": 3}, False),
    ],
)
def test_what_is_expected_of_an_upgrade(changes, fits):
    has = {"installs": 1, "starts": 2, "llm": 70, "build": 65, "built": 66, "status": 0}
    has |= changes
    install = {"name": "aptitude", "args": ["full-upgrade"], "pids": [1, 2]}
    install |= {"time": 50, "ended": 60}
    result = {
        "programs": [install | {"pids": [], "time": 45, "ended": 45}]
        + [install] * has["installs"]
        + [
            {
                "name": "dkms",
                "pids": [3, 4],
                "time": has["build"],
            }
            | ({"ended": has["built"]} if has["built"] else {})
        ],
        "llm": [{"time": 10}, {"time": has["llm"]}][: has["starts"]],
        "output": [],
        "status": has["status"],
    }
    if fits:
        live.expect("x", result, 1, 2, (0,))
    else:
        with pytest.raises(live.Failed):
            live.expect("x", result, 1, 2, (0,))


@pytest.mark.parametrize(
    "said, started, why",
    [
        ("Main process exited, code=exited, status=226/NAMESPACE\n", False, None),
        ("Main process exited, code=exited, status=226/NAMESPACE\n", True, "started"),
        ("Dependency failed for the miner.\n", False, "systemd says"),
        ("", False, "systemd says"),
    ],
)
def test_a_start_without_a_permit_has_to_fail_for_that(
    system, monkeypatch, said, started, why
):
    """The unit then ends with 226, before anything of the miner's has run."""
    system.refuse["systemctl start wangcoin-miner"] = (1, "failed")

    def answer(words, text, real=system.answer):
        if words[0] != "journalctl":
            return real(words, text)
        assert "_PID=1" in words and words[-1].startswith("UNIT=wangcoin-miner")
        return 0, said, ""

    system.answer = answer
    run = live.Live()
    monkeypatch.setattr(run, "pids", lambda n: {7} if started else set())
    if why:
        with pytest.raises(live.Failed, match=why):
            live.nothing_starts(run, "after", "status=226/")
    else:
        live.nothing_starts(run, "after", "status=226/")


# What systemd said about a start by hand that the restarted controller stopped after
# 32 ms, before the unit's program ran, and what the controller said.
UNIT_0 = live.cards.miner_unit(0)
KILLED = f"""Starting {UNIT_0} - wangcoin miner on card 0...
{UNIT_0}: Main process exited, code=killed, status=9/KILL
{UNIT_0}: Failed with result 'signal'.
Stopped {UNIT_0} - wangcoin miner on card 0.
"""
STOP = "card 0: stop: not sampled yet\n"
NO_PERMIT = "Main process exited, code=exited, status=226/NAMESPACE\n"
RAN = f"Started {UNIT_0} - wangcoin miner on card 0.\n"
SKIPPED = (
    f"{UNIT_0} - wangcoin miner on card 0 was skipped because of an"
    " unmet condition check (ConditionPathExists=/var/lib/wangcoin/enabled).\n"
)
LATE = "after: systemd says 'status=226/' about a miner's start: not within 10 s"


def play_journal(system, restarted, said, done, stops, n=0):
    """The journal for nothing_starts(): systemd's lines about the start by hand, and
    since `restarted` the starts that systemd has finished and the controller's lines.
    An answer takes a second. It returns the times at which the answers came."""
    unit, begun = f"wangcoin-miner@{n}.service", system.clock.time()
    waited, came = system.clock.monotonic() + 10, []
    found = {
        ("_PID=1", f"UNIT={unit}"): (begun, said),
        (f"UNIT={unit}", "JOB_TYPE=start", "JOB_RESULT=done"): (restarted, done),
        ("_SYSTEMD_UNIT=wangcoin.service",): (restarted, stops),
    }

    def answer(words, text, real=system.answer):
        if words[0] != "journalctl":
            return real(words, text)
        match = tuple(words[6:])
        # At what there is since the restart, it looks once, and only after the 10 s.
        assert "_PID=1" in match or system.clock.monotonic() >= waited
        since, lines = found[match] if "_PID=1" in match else found.pop(match)
        where = ["--namespace=+wangcoin", f"--since=@{since:.6f}", "-q", "-o", "cat"]
        assert words[1:6] == where
        system.clock.sleep(1)
        came.append(system.clock.monotonic())
        return 0, lines, ""

    system.answer = answer
    return came


def looks_since_restart(system):
    """What it asked the journal besides systemd's lines about the start by hand."""
    return [call for call in system.called("journalctl") if "_PID=1" not in call]


@pytest.mark.parametrize(
    "said, done, stops, told, pid, why",
    [
        (KILLED, "", STOP, True, False, None),
        ("", "", STOP, True, False, None),  # stopped before systemd had forked anything
        (KILLED, "", STOP, False, False, LATE),  # nobody says when the restart was
        # a finished start is what it names, with the controller's stop or without
        (KILLED, RAN, STOP, True, False, "systemd has started a miner after"),
        (KILLED, RAN, "", True, False, "systemd has started a miner after"),
        (KILLED, "", "", True, False, LATE),
        (KILLED, "", "card 1: stop: not sampled yet\n", True, False, LATE),
        (KILLED, "", "card 0: `fake` ended with -9\n", True, False, LATE),
        (KILLED, "", "ignored card 0: stop: not sampled yet\n", True, False, LATE),
        (KILLED, "", "card 0: stop requested\n", True, False, LATE),
        (KILLED, "", " " + STOP, True, False, LATE),  # not at the line's beginning
        (KILLED, "", "card 1: stop: not sampled yet\n" + STOP, True, False, None),
        (KILLED, "", STOP, True, True, "a miner was started after"),
        (NO_PERMIT, RAN, "", True, False, None),  # systemd's reason: no look beyond it
    ],
)
def test_a_start_that_the_restarted_controller_has_stopped_is_as_good(
    system, monkeypatch, said, done, stops, told, pid, why
):
    """Then systemd does not get to the missing permit. The controller has to say that
    it stopped the miner, and systemd must not have finished a start since the restart."""
    system.refuse["systemctl start wangcoin-miner"] = (1, "failed")
    restarted = system.clock.time() - 40
    came = play_journal(system, restarted, said, done, stops)
    run, looked = live.Live(), []

    def pids(n):
        looked.append(system.clock.monotonic())
        return {7} if pid else set()

    monkeypatch.setattr(run, "pids", pids)
    more = (restarted,) if told else ()
    if why:
        with pytest.raises(live.Failed, match=why):
            live.nothing_starts(run, "after", "status=226/", *more)
    else:
        live.nothing_starts(run, "after", "status=226/", *more)
        # The watch lasts ten seconds from the journal's last answer, and no longer.
        assert came[-1] + 9.5 <= looked[-1] <= came[-1] + 10
    if not told or said == NO_PERMIT:
        assert not looks_since_restart(system)


@pytest.mark.parametrize("after", [0, 10])
def test_a_journal_that_cannot_be_read_stays_a_failure(system, monkeypatch, after):
    """Only ten seconds without systemd's reason let a stopped start pass, and not
    another failure, even if it comes when the ten seconds are over."""
    restarted = system.clock.time() - 40
    play_journal(system, restarted, KILLED, "", STOP)
    fails = system.clock.monotonic() + after
    error = live.Failed("journalctl ended with 2: no journal")

    def answer(words, text, real=system.answer):
        found = real(words, text)  # takes a second, at whose end it may fail
        if "_PID=1" in words and system.clock.monotonic() >= fails:
            raise error
        return found

    system.answer = answer
    run = live.Live()
    monkeypatch.setattr(run, "pids", lambda n: set())
    with pytest.raises(live.Failed) as failed:
        live.nothing_starts(run, "after", "status=226/", restarted)
    assert failed.value is error
    assert not looks_since_restart(system)


def test_a_reason_that_systemd_gives_after_nine_seconds_counts(system, monkeypatch):
    """And then it looks at nothing that there is since the restart."""
    restarted = system.clock.time() - 40
    play_journal(system, restarted, NO_PERMIT, RAN, "")
    comes = system.clock.monotonic() + 9

    def answer(words, text, real=system.answer):
        if "_PID=1" in words and system.clock.monotonic() < comes:
            return 0, "", ""
        return real(words, text)

    system.answer = answer
    run = live.Live()
    monkeypatch.setattr(run, "pids", lambda n: set())
    live.nothing_starts(run, "after", "status=226/", restarted)
    assert not looks_since_restart(system)


@pytest.mark.parametrize("said, looks", [(KILLED, 2), (NO_PERMIT, 0)])
def test_a_miner_that_comes_late_in_the_watch_is_seen(system, monkeypatch, said, looks):
    """The watch lasts ten seconds from the last that it read in the journal: after a
    start that the controller has stopped, and after systemd's reason all the same."""
    restarted = system.clock.time() - 40
    came = play_journal(system, restarted, said, "", STOP)
    run = live.Live()

    def pids(n):
        assert len(looks_since_restart(system)) == looks  # the watch comes after them
        return {7} if system.clock.monotonic() >= came[-1] + 9.9 else set()

    monkeypatch.setattr(run, "pids", pids)
    with pytest.raises(live.Failed, match="a miner was started after"):
        live.nothing_starts(run, "after", "status=226/", restarted)


def test_the_card_is_the_lowest_of_the_run_and_any_reason_of_a_stop_counts(
    system, monkeypatch
):
    """The unit that it starts, the controller's line and the watch are that card's."""
    restarted = system.clock.time() - 40
    play_journal(system, restarted, "", "", "card 2: stop: GPU claim x\n", 2)
    run, watched = live.Live(), set()
    del run.cards[0], run.cards[1]
    monkeypatch.setattr(run, "pids", lambda n: watched.add(n) or set())
    live.nothing_starts(run, "after", "status=226/", restarted)
    assert system.called("systemctl") == [f"systemctl start {live.cards.miner_unit(2)}"]
    assert watched == {2}


@pytest.mark.parametrize("said", [SKIPPED, NO_PERMIT])
def test_the_reason_is_the_one_that_the_caller_names(system, monkeypatch, said):
    """While mining is switched off it is another one than the missing permit."""
    play_journal(system, None, said, "", "")
    run, why = live.Live(), "unmet condition check"
    monkeypatch.setattr(run, "pids", lambda n: set())
    if said == SKIPPED:
        live.nothing_starts(run, "off", why)
    else:
        late = f"off: systemd says {why!r} about a miner's start: not within 10 s"
        with pytest.raises(live.Failed, match=late):
            live.nothing_starts(run, "off", why)


def test_the_case_says_when_it_restarted_the_controller(system, monkeypatch):
    """The time is from before the restart, and goes with the start right after it."""
    run = live.Live()
    run.begin()
    asked, seen = [], []

    def answer(words, text, real=system.answer):
        if words[:2] == ["systemctl", "restart"]:
            asked.append(system.clock.time())
            system.clock.sleep(2)  # so a time taken after the restart is another one
            [system.stop(n) for n in ORDER]  # the miners are bound to the controller
        return real(words, text)

    def nothing_starts(_, when, why, restarted=None):
        seen.append((when, why, restarted))

    system.answer = answer
    monkeypatch.setattr(live, "alive", lambda pid: False)
    monkeypatch.setattr(run, "gone", lambda *_: 0)  # System leaves the miners there
    monkeypatch.setattr(live, "nothing_starts", nothing_starts)
    live.controller(run)
    (before,) = asked
    assert seen == [
        ("right after a restart", "status=226/", before),
        ("while mining is switched off", "unmet condition check", None),
    ]


@pytest.mark.parametrize(
    "exits, why",
    [
        ({"-9": 400, "75": 100, "76": 400, "77": 90, "0": 10}, None),
        ({"-9": 1, "76": 998, "226": 1}, "ended with 226"),
        ({"76": 1000}, "never met"),
        ({"-9": 1000}, "never met"),
    ],
)
def test_how_the_miners_of_a_race_may_end(exits, why):
    if why:
        with pytest.raises(live.Failed, match=why):
            live.judge_exits(exits)
    else:
        live.judge_exits(exits)


@pytest.mark.parametrize(
    "places, same",
    [("5\n5\n4\n", True), ("5\n6\n4\n", False), ("4\n4\n4\n", False)],
)
def test_whether_a_miner_is_in_the_network_of_its_card(system, places, same):
    def answer(words, text, real=system.answer):
        if words[0] == "stat":
            assert words[-3:] == [f"/proc/{x}/ns/net" for x in (7, 8, "self")]
            return 0, places, ""
        return (0, "8\n", "") if "MainPID" in words else real(words, text)

    system.answer = answer
    assert live.in_its_network(0, 7) is same


@pytest.mark.parametrize(
    "goes_to, right", [("1.1.1.1:443", True), ("1.0.0.1:443", False)]
)
def test_the_forwarder_goes_where_it_says(system, monkeypatch, goes_to, right):
    texts = {
        "/run/wangcoin-fwd/fake-0": "1.1.1.1\n",
        "/proc/8/cmdline": f"proxyd\0--exit-idle-time=60\0{goes_to}\0",
    }
    monkeypatch.setattr(live, "listening_name", lambda: ("x", "127.1.0.1", 443))
    monkeypatch.setattr(
        live, "Path", lambda x: SimpleNamespace(read_text=lambda: texts[x])
    )

    def run(*words, **_):
        what = "8" if "MainPID" in words else "id"
        return SimpleNamespace(stdout=f"{what}\n", returncode=0)

    monkeypatch.setattr(live, "run", run)
    monkeypatch.setattr(live, "root", run)
    if right:
        assert live.through_forwarder(0) == ("id", "1.1.1.1")
    else:
        with pytest.raises(live.Failed, match="goes to 1.0.0.1:443, not to 1.1.1.1"):
            live.through_forwarder(0)


def test_what_a_run_starts_can_be_found_after_its_death(real):
    assert live.run("printenv", live.MARK).stdout == "1\n"


@pytest.fixture
def rehearsal(monkeypatch, tmp_path):
    """rehearse() with an upgrade that installs for a while and then starts the LLM."""
    monkeypatch.setattr(live, "WORK", tmp_path)
    monkeypatch.setattr(live, "start_llm_stand_in", lambda run: None)
    child = subprocess.Popen(["sleep", "1"])
    entry = {"name": "aptitude", "args": ["full-upgrade"], "pid": 1}
    entry |= {"pids": [child.pid], "time": 5}
    (tmp_path / "stand-in.log").write_text(json.dumps(entry) + "\n")
    start = {"time": 9, "gpu_job": 0, "reserved": 0}
    (tmp_path / "llm.log").write_text(json.dumps(start) + "\n")
    process = SimpleNamespace(poll=child.poll, returncode=0)
    job = SimpleNamespace(process=process, lines=[])
    monkeypatch.setattr(live, "start_copy", lambda *_: (job, 1))
    (tmp_path / "sampler").touch()
    run = SimpleNamespace(
        p=SimpleNamespace(state=tmp_path),
        cards={0: "a", 1: "b"},
        figures={},
        mine=lambda: None,
        mined_on=lambda: [],
        counting=lambda place: child.poll() is None,
        why_no_sample=lambda: "maintenance",
    )
    yield run
    child.kill()
    child.wait()


def test_a_rehearsal(rehearsal):
    assert live.rehearse(rehearsal, "x")["status"] == 0


def test_a_miner_beside_a_package_program(rehearsal):
    rehearsal.mined_on = lambda: [1]
    with pytest.raises(live.Failed, match="a miner on card 1 while"):
        live.rehearse(rehearsal, "x")


@pytest.mark.parametrize(
    "changes, why",
    [
        ({}, None),
        ({"mined_on": lambda: [1]}, "a miner on card 1"),
        ({"counting": lambda place: []}, "no reservation"),
        ({"why_no_sample": lambda: ""}, "a GPU sample was tried"),
    ],
)
def test_a_package_program_whose_launchers_are_gone(rehearsal, changes, why):
    vars(rehearsal).update(changes)
    child = subprocess.Popen(["sleep", "0.6"])
    try:
        if why:
            with pytest.raises(live.Failed, match=why):
                live.package_alone(rehearsal, child.pid, 5)
        else:
            assert live.package_alone(rehearsal, child.pid, 5)
    finally:
        child.wait()


def test_a_sample_beside_a_package_program(rehearsal, tmp_path):
    """One that has begun before."""
    with open(tmp_path / "sampler") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        with pytest.raises(live.Failed, match="sample runs beside"):
            live.rehearse(rehearsal, "x")


def test_a_package_program_without_a_reservation(rehearsal):
    rehearsal.counting = lambda place: False
    with pytest.raises(live.Failed, match="no reservation while"):
        live.rehearse(rehearsal, "x")


@pytest.mark.parametrize("why", ["", "nvml: it tried"])
def test_a_gpu_sample_beside_a_package_program(rehearsal, why):
    rehearsal.why_no_sample = lambda: why
    with pytest.raises(live.Failed, match="GPU sample"):
        live.rehearse(rehearsal, "x")


def test_a_copy_that_asked_sudo_for_something_else(rehearsal):
    (live.WORK / "refused.log").write_text("snap refresh\n")
    with pytest.raises(live.Failed, match="snap refresh"):
        live.rehearse(rehearsal, "x")


@pytest.mark.parametrize("wrong", [{"gpu_job": 1}, {"reserved": 1}])
def test_an_llm_that_comes_back_too_early(rehearsal, wrong):
    start = {"time": 9, "gpu_job": 0, "reserved": 0} | wrong
    (live.WORK / "llm.log").write_text(json.dumps(start) + "\n")
    with pytest.raises(live.Failed, match="too early"):
        live.rehearse(rehearsal, "x")


def test_a_service_that_somebody_uses_is_left_alone(monkeypatch):
    calls = []

    def run(*argv, **_):
        calls.append(argv)
        return SimpleNamespace(stdout="active\n")

    monkeypatch.setattr(live, "run", run)
    with pytest.raises(live.Skipped, match="somebody uses it"):
        live.start_service(SimpleNamespace(), "llm")
    with pytest.raises(live.Skipped, match="somebody uses it"):
        live.wolf_dead(SimpleNamespace(cards={0: "a"}))
    assert {argv[2] for argv in calls} == {"show"}


class Units:
    """systemctl for the unit of one service. `bash -ic WORD` starts or stops it."""

    def __init__(self, monkeypatch):
        self.state, self.invocation, self.said = "inactive", "old", []
        self.games = ""  # the containers in which somebody plays
        self.jobs = []  # what systemd says about its queue, one after the other
        monkeypatch.setattr(live, "run", self.run)

    def run(self, *argv, **_):
        self.said.append(argv)
        out = f"{self.state}\n"
        if "InvocationID" in argv:
            out = f"{self.invocation}\n"
        if argv[0] == "docker":
            out = self.games
        if "Job" in argv:
            out = f"{self.jobs.pop(0) if self.jobs else ''}\n"
        if argv[0] == "bash":
            self.state = "inactive"
        return SimpleNamespace(stdout=out, returncode=0)

    def stopped(self):
        """The words that have stopped something."""
        return [argv[2] for argv in self.said if argv[0] == "bash"]


def noted(system, name="llm", **changes):
    """A run that has started a service, and what it has noted."""
    run = live.Live()
    was = {"boot": BOOT, "before": "old", "id": "ours"} | changes
    run.save(started={name: was})
    return run


@pytest.mark.parametrize(
    "now, changes, stops",
    [
        ("ours", {}, True),
        ("new", {}, False),  # somebody has started it again, or systemd has
        ("ours", {"boot": "another"}, False),
        ("new", {"id": ""}, False),  # killed between the start and the note
        ("", {"id": ""}, False),  # and systemd does not tell
    ],
)
@pytest.mark.parametrize("earlier", [False, True])
def test_only_the_service_we_started_is_stopped(
    system, monkeypatch, now, changes, stops, earlier
):
    run = noted(system, **changes)
    run.earlier = earlier
    monkeypatch.setattr(run, "foreign", lambda: None)
    units = Units(monkeypatch)
    units.state, units.invocation = "active", now
    if stops:
        run.stop_services()
        assert run.saved["started"] == {} and units.stopped() == ["llm-stop"]
    else:
        with pytest.raises(live.Failed, match="llama-server.service is on.*llm-stop"):
            run.stop_services()
        assert run.saved["started"] and units.stopped() == []


@pytest.mark.parametrize("earlier", [False, True])
def test_after_a_killed_run_the_photo_editor_stays_on(system, monkeypatch, earlier):
    """Somebody may have come to work in it since."""
    run = noted(system, "comfy-edit")
    run.earlier = earlier
    monkeypatch.setattr(run, "foreign", lambda: None)
    units = Units(monkeypatch)
    units.state, units.invocation = "active", "ours"
    if earlier:
        with pytest.raises(live.Failed, match="photoedit-stop"):
            run.stop_services()
        assert run.saved["started"] and units.stopped() == []
    else:
        run.stop_services()
        assert units.stopped() == ["photoedit-stop"]


@pytest.mark.parametrize("saved", [{"started": {"llm": {}}}, {"wolf": True}])
def test_after_a_killed_run_no_service_is_touched_beside_other_people(
    system, monkeypatch, saved
):
    run = live.Live()
    run.save(**saved)
    run.earlier = True
    monkeypatch.setattr(run, "foreign", lambda: "process 7 uses a GPU")
    monkeypatch.setattr(live, "wolf_down", lambda: pytest.fail("it was"))
    units = Units(monkeypatch)
    if "wolf" in saved:
        live.write(live.wolf_drop_in(), "x")
    with pytest.raises(live.Failed, match="process 7"):
        run.stop_services()
        run.free_wolf()
    assert run.saved == saved and not live.wolf_drop_in().exists()
    # Wolf's own cleanup works again, whatever comes next.
    reload = [("systemctl", "--user", "daemon-reload")]
    assert units.said == (reload if "wolf" in saved else [])


def test_a_start_that_is_still_queued_is_waited_for(system, monkeypatch):
    """The command that asked for it was killed; the service comes up all the same."""
    run, units = noted(system), Units(monkeypatch)
    units.jobs = ["71", "71", ""]

    def comes(seconds, real=system.clock.sleep):
        real(seconds)
        if not units.jobs[1:]:
            units.state, units.invocation = "active", "ours"

    monkeypatch.setattr(system.clock, "sleep", comes)
    run.stop_services()
    assert units.stopped() == ["llm-stop"] and run.saved["started"] == {}


def test_without_a_service_nobody_is_asked_about(system, monkeypatch):
    run = live.Live()
    run.earlier = True
    monkeypatch.setattr(run, "foreign", lambda: "process 7 uses a GPU")
    run.stop_services()
    run.free_wolf()


@pytest.mark.parametrize("plays", [True, False])
def test_wolf_is_not_stopped_while_somebody_plays(system, monkeypatch, plays):
    run = noted(system, "wolf")
    run.save(wolf=True)
    units = Units(monkeypatch)
    units.state, units.invocation, units.games = "active", "ours", "1a2b" * plays
    monkeypatch.setattr(live, "wolf_down", lambda: units.said.append("down"))
    if plays:
        for step in (run.stop_services, run.free_wolf):
            with pytest.raises(live.Failed, match="somebody plays"):
                step()
        units.state = "failed"  # a game goes on without Wolf's service
        with pytest.raises(live.Failed, match="somebody plays"):
            run.free_wolf()
        assert units.stopped() == [] and "down" not in units.said
        assert run.saved["started"] and run.saved["wolf"]
    else:
        run.stop_services()
        run.free_wolf()
        assert units.stopped() == ["stream-stop"]
        after = units.said[units.said.index("down") + 1 :]
        assert "reset-failed" in after[0] and not run.saved["wolf"]


@pytest.mark.parametrize(
    "last, reserved, does",
    [
        ("ours", False, "cleans up"),
        ("", False, "cleans up"),
        ("new", True, "says so"),
        ("new", False, "nothing"),  # its users have cleaned up
    ],
)
def test_undo_cleans_up_only_after_our_own_wolf(
    system, monkeypatch, last, reserved, does
):
    run, did = live.Live(), []
    run.save(wolf="ours")
    run.earlier = True
    Units(monkeypatch).invocation = last
    monkeypatch.setattr(run, "foreign", lambda: None)
    monkeypatch.setattr(live, "wolf_down", lambda: did.append("down"))
    if reserved:
        system.host.hold(1, "sticky", "wolf")
        with pytest.raises(live.Failed, match="has run again"):
            run.free_wolf()
        assert did == [] and run.saved["wolf"] == "ours"
    else:
        run.free_wolf()
        assert did == ["down"] * (does == "cleans up") and not run.saved["wolf"]


def test_a_wolf_that_still_counts_as_failed_stays_noted(system, monkeypatch):
    run = noted(system, "wolf")
    run.save(wolf=True)
    Units(monkeypatch).state = "failed"
    monkeypatch.setattr(live, "wolf_down", lambda: None)
    with pytest.raises(live.Failed, match="counts as failed"):
        run.free_wolf()
    assert run.saved["wolf"]


def test_nobody_is_thrown_out_of_a_game(system, monkeypatch):
    """Not even by the case that kills Wolf. The driver may list a game under another
    kind than those that compute."""
    run = live.Live()
    killed = []

    def answer(words, text, real=system.answer):
        if words[0] == "docker":
            return 0, "1a2b\n", ""
        if "KILL" in words:
            killed.append(words)
        return real(words, text)

    system.answer = answer
    monkeypatch.setattr(live.Service, "stopped", lambda service: True)
    monkeypatch.setattr(live, "start_service", lambda run, name: run.save(wolf=True))
    assert run.foreign() is None  # Wolf is not ours: then this is not our affair
    with pytest.raises(live.Skipped, match="somebody plays"):
        live.wolf_dead(run)
    assert killed == [] and "somebody plays" in run.foreign()


@pytest.mark.parametrize("now", ["ours", "somebody's", "somebody's a moment later"])
def test_only_our_own_wolf_is_killed_and_spoilt(system, monkeypatch, now):
    """As long as it is not shown to be ours, its cleanup stays the normal one."""
    run = live.Live()
    did = []

    def start(run, name):
        assert not live.wolf_drop_in().exists()
        run.save(
            wolf=True, started={"wolf": {"boot": BOOT, "before": "", "id": "ours"}}
        )
        return [1]

    def answer(words, text, real=system.answer):
        if "InvocationID" in words:
            early = "later" in now and not live.wolf_drop_in().exists()
            return 0, "ours\n" if early else f"{now}\n", ""
        if "KILL" in words:
            did.append(live.wolf_drop_in().exists())
            raise live.Failed("enough")
        return real(words, text)

    system.answer = answer
    monkeypatch.setattr(live.Service, "stopped", lambda service: True)
    monkeypatch.setattr(live, "start_service", start)
    with pytest.raises(live.Failed, match="enough" if now == "ours" else "again"):
        live.wolf_dead(run)
    assert did == ([True] if now == "ours" else [])
    assert live.wolf_drop_in().exists() == (now != "somebody's")


def test_an_llm_that_an_upgrade_has_stopped_may_come_back(system, monkeypatch):
    run = noted(system)
    Units(monkeypatch)
    with system.host.locked(system.home / "run.lock"):
        with pytest.raises(live.Failed, match="upgrade.*llm-stop"):
            run.stop_services()
    assert run.saved["started"]
    run.stop_services()
    assert run.saved["started"] == {}


class Start:
    """`bash -ic llm-start`: after some looks at the unit it has another start."""

    def __init__(self, units, looks=3, code=0, new="ours"):
        self.units, self.left, self.code, self.new = units, looks, code, new
        self.process, self.seen = SimpleNamespace(poll=self.poll), []
        self.ended = False

    def poll(self):
        self.left -= 1
        if self.left == 0:
            self.units.state, self.units.invocation = "active", self.new
        return self.code if self.ended or self.code else None

    def good(self, seconds):
        self.ended = True
        if self.code:
            raise live.Failed("it ended with 1")


def starting(system, monkeypatch, start):
    run = live.Live()
    monkeypatch.setattr(run, "mine", lambda *_: None)
    monkeypatch.setattr(live, "Job", lambda *argv: start)
    monkeypatch.setattr(
        run, "counting", lambda n: [SimpleNamespace(target="x/llama-server.service")]
    )
    return run


def test_whose_start_it_is_is_noted_before_the_service_is_ready(system, monkeypatch):
    units = Units(monkeypatch)
    start = Start(units)
    run = starting(system, monkeypatch, start)
    notes, real = [], run.save

    def save(**changes):
        real(**changes)
        notes.append((dict(changes["started"]["llm"]), start.ended, live.HOLD))

    monkeypatch.setattr(run, "save", save)
    assert live.start_service(run, "llm") == ORDER
    was = {"boot": BOOT, "before": "old", "id": ""}
    # In between, no signal is let through.
    assert notes[:2] == [(was, False, False), (was | {"id": "ours"}, False, True)]
    assert not live.HOLD and run.saved["started"]["llm"]["id"] == "ours"


@pytest.mark.parametrize("name", ["llm", "wolf"])
def test_each_start_of_wolf_has_its_cleanup_checked(system, monkeypatch, name):
    """Its service can end as `failed` with containers and reservations left."""
    units = Units(monkeypatch)
    run = starting(system, monkeypatch, Start(units))
    hold = SimpleNamespace(target=f"x/{live.SERVICES[name].unit} wolf")
    monkeypatch.setattr(run, "counting", lambda n: [hold])
    live.start_service(run, name)
    assert bool(run.saved.get("wolf")) == (name == "wolf")


def test_a_start_that_fails_leaves_nothing_that_is_ours(system, monkeypatch):
    units = Units(monkeypatch)
    run = starting(system, monkeypatch, Start(units, looks=99, code=1))
    with pytest.raises(live.Failed, match="ended with 1"):
        live.start_service(run, "llm")
    assert run.saved["started"]["llm"]["id"] == "" and not live.HOLD


def test_a_service_that_starts_twice_is_not_ours(system, monkeypatch):
    units = Units(monkeypatch)
    start = Start(units)
    run = starting(system, monkeypatch, start)
    good = start.good
    start.good = lambda s: good(s) or setattr(units, "invocation", "again")
    with pytest.raises(live.Failed, match="started again"):
        live.start_service(run, "llm")
    assert run.saved["started"]["llm"]["id"] == "ours"


def test_a_case_that_cannot_be_undone_halfway_fails(monkeypatch):
    run = SimpleNamespace(cleanup=lambda: False)
    with pytest.raises(live.Failed, match="undone"):
        live.Live.tidy(run)
    run.cleanup = lambda: True
    live.Live.tidy(run)


@pytest.mark.parametrize("name", ["survivors", "install-race"])
def test_a_case_with_cleanups_of_its_own_fails_if_one_does(system, monkeypatch, name):
    run = live.Live()
    job = SimpleNamespace(process=SimpleNamespace(pid=1))

    def alone(*_, also=lambda: None):
        also()
        system.clock.sleep(45)
        return True

    for what, value in {
        "mine": None,
        "decide": None,
        "install_again": None,
        "job": job,
        "late_start": 76,
        "memory": {n: (21 << 10, 24 << 10) for n in ORDER},
        "pids": {9},
    }.items():
        monkeypatch.setattr(run, what, lambda *_, value=value, **__: value)
    looks = [set(), {7}]  # the worker opens its GPU after the first look
    monkeypatch.setattr(
        run, "on_gpu", lambda _: looks.pop(0) if looks[1:] else looks[0]
    )
    monkeypatch.setattr(live, "alive", lambda pid: pid == 7)
    monkeypatch.setattr(run, "alone", alone)
    for what, value in {
        "worker_script": ("script", "pid"),
        "worker_of": 7,
        "lineage": [1, 2, 3],
        "kill": None,
        "uninstall": None,
        "installer": None,
        "name_of": "sh",
    }.items():
        monkeypatch.setattr(live, what, lambda *_, value=value, **__: value)
    monkeypatch.setattr(live.shutil, "copy", lambda a, b: b)
    monkeypatch.setattr(run, "cleanup", lambda: False)
    with pytest.raises(live.Failed, match="could not be undone"):
        live.CASES[name].test(run)


@pytest.mark.parametrize(
    "drop_in, profiles, why",
    [
        ("wangcoin-miner@.service.d/endpoints.conf", ["fake"], None),
        ("wangcoin.service.d/mine.conf", ["fake"], "mine.conf for good"),
        ("wangcoin.service.wants/x.service", ["fake"], "x.service for good"),
        ("etc/payout/pearl.json", ["fake"], "pearl.json for good"),
        ("etc/host.json.bak", ["fake"], "host.json.bak for good"),
        (None, ["fake", "real"], "archives may be gone"),
    ],
)
def test_nothing_is_uninstalled_that_may_not_come_back(
    system, monkeypatch, tmp_path, drop_in, profiles, why
):
    monkeypatch.setattr(live, "ETC_UNITS", tmp_path)
    if drop_in:
        live.write(tmp_path / drop_in, "")
    run = live.Live()
    run.host["profiles"], did = profiles, []
    said = SimpleNamespace(returncode=0, stdout="")

    def installer(action, ok=(0,)):
        did.append(action)
        return said

    monkeypatch.setattr(live, "installer", installer)
    if why:
        with pytest.raises(live.Skipped, match=why):
            live.uninstall(run)
        assert did == [] and "uninstalled" not in run.saved
    else:
        live.uninstall(run)
        assert did == ["check", "uninstall"] and run.saved["uninstalled"]
        said.returncode, said.stdout = 1, "differs: /opt/x\n"
        with pytest.raises(live.Skipped, match="differs: /opt/x"):
            live.uninstall(run)
        assert did[2:] == ["check"]


@pytest.mark.parametrize(
    "name, alive, on_gpu, why",
    [
        ("survivors", False, {7}, "ended with its launchers"),
        ("install-race", True, {7}, "had opened its GPU before"),
    ],
)
def test_a_worker_that_proves_nothing(system, monkeypatch, name, alive, on_gpu, why):
    run = live.Live()
    job = SimpleNamespace(process=SimpleNamespace(pid=1))
    for what, value in (
        ("mine", None),
        ("decide", None),
        ("install_again", None),
        ("job", job),
        ("late_start", 76),
        ("memory", {n: (21 << 10, 24 << 10) for n in ORDER}),
        ("on_gpu", on_gpu),
        ("pids", {9}),
    ):
        monkeypatch.setattr(run, what, lambda *_, value=value, **__: value)
    for what, value in (
        ("worker_script", ("script", "pid")),
        ("worker_of", 7),
        ("lineage", [1, 2, 3]),
        ("kill", None),
        ("uninstall", None),
        ("installer", None),
        ("name_of", "sh"),
        ("alive", alive),
    ):
        monkeypatch.setattr(live, what, lambda *_, value=value, **__: value)
    monkeypatch.setattr(live.shutil, "copy", lambda a, b: b)
    with pytest.raises(live.Failed, match=why):
        live.CASES[name].test(run)


def test_a_service_of_ours_that_has_ended_is_no_problem(system, monkeypatch):
    run = noted(system)
    Units(monkeypatch).invocation = "b"
    run.stop_services()
    assert run.saved["started"] == {}


def test_a_service_that_somebody_starts_meanwhile_is_left_alone(monkeypatch):
    units = Units(monkeypatch)
    saved = {}

    def mine():
        units.state = "active"  # while the miners fill their cards

    run = SimpleNamespace(cards={0: "a"}, mine=mine, saved=saved, save=saved.update)
    with pytest.raises(live.Skipped, match="somebody uses it"):
        live.start_service(run, "llm")
    assert not saved and not [argv for argv in units.said if argv[0] == "bash"]


@pytest.mark.parametrize(
    "name, reserved, used, fits",
    [
        ("llm", [0, 1, 2, 3], {0, 1, 2, 3}, True),
        ("llm", [0, 1, 2], {0, 1, 2}, False),
        ("comfy-image", [1], {1}, True),
        ("comfy-image", [1, 2], {1}, False),
        ("comfy-image", [1], {2}, False),
        ("wolf", [1, 3], {3}, True),
        ("wolf", [3], {3}, False),
        ("wolf", [1, 3], {0}, False),
    ],
)
def test_the_cards_a_service_should_have(name, reserved, used, fits):
    log = "wolf-up: GPU x at y: /dev/nvidia3 (NVENC also /dev/nvidia1) /dev/dri/card3\n"
    if fits:
        live.judge_cards(name, reserved, used, ORDER, log)
    else:
        with pytest.raises(live.Failed):
            live.judge_cards(name, reserved, used, ORDER, log)


# --- after a reboot


@pytest.fixture
def booted(system, monkeypatch):
    """A host that has just come up as it should."""
    system.clock.now = 1000.0
    system.units |= {"wangcoin.service": "active", "wangcoin-market.timer": "active"}
    run = live.Live()
    run.boot = {"id": "another", "until": system.clock.time() + 9000}
    run.starts = {"wangcoin.service": 20, "wangcoin-market.timer": 5}
    run.starts |= dict.fromkeys(range(4), 650)
    run.refused = ""
    run.doing = dict.fromkeys(ORDER, "mining")
    run.miners = dict.fromkeys(ORDER, {5})
    monkeypatch.setattr(
        run, "pids", lambda n: set() if run.doing[n] == "used" else run.miners[n]
    )
    monkeypatch.setattr(run, "on_gpu", lambda n: {1 if run.doing[n] == "used" else 5})
    monkeypatch.setattr(run, "card", lambda n: {"doing": run.doing[n], "why": "why"})

    def answer(words, text, real=system.answer):
        if words[0] != "journalctl":
            return real(words, text)
        if "gpu-yield" in words:
            return 0, run.refused, ""
        unit = next(x for x in words if x.startswith("UNIT=")).removeprefix("UNIT=")
        n = int(unit[15]) if "miner" in unit else unit
        at = run.starts.get(n)
        entry = json.dumps({"__MONOTONIC_TIMESTAMP": str(int((at or 0) * 1e6))})
        return 0, f"{entry}\n" if at else "", ""

    system.answer = answer
    monkeypatch.setattr(live.Path, "exists", lambda path: True)
    return run


def test_a_good_boot(booted):
    booted.doing[2], booted.starts[2] = "used", None
    assert live.boot_check(booted) == "mined on after 630 s; in use: [2]"


@pytest.mark.parametrize(
    "change, why",
    [
        (lambda run: run.starts.update({"wangcoin.service": 400}), "with the boot"),
        (lambda run: run.starts.pop("wangcoin.service"), "with the boot"),
        (lambda run: run.starts.pop("wangcoin-market.timer"), "with the boot"),
        (lambda run: run.starts.update({1: 600}), "card 1: a miner 580 s after"),
        (lambda run: run.starts.pop(1), "card 1: no start"),
        (lambda run: run.miners.update({1: set()}), "card 1: a miner that uses it"),
        (lambda run: run.doing.update({3: "waiting"}), "card 3 is free and not mined"),
        (lambda run: run.doing.update(dict.fromkeys(ORDER, "used")), "says nothing"),
        (lambda run: setattr(run, "refused", "refused: card 1: x\n"), "refused"),
    ],
)
def test_a_boot_that_went_wrong(booted, change, why):
    change(booted)
    with pytest.raises(live.Failed, match=why):
        live.boot_check(booted)


@pytest.mark.parametrize(
    "why, seconds, fails",
    [
        ("unused for 20 of 600 s", 300, None),
        ("unused for 20 of 600 s", 9999, "after ten unused minutes"),
        ("the network of its last run is ending", 9999, "free and not mined on"),
    ],
)
def test_a_card_whose_job_has_just_ended_waits(
    booted, system, monkeypatch, why, seconds, fails
):
    """Then it has to be mined on: a clock that always begins anew would say the same."""
    real, begin = booted.card, system.clock.now
    row = {"doing": "waiting", "why": why}
    monkeypatch.setattr(
        booted,
        "card",
        lambda n: row if n == 2 and system.clock.now < begin + seconds else real(n),
    )
    if fails:
        with pytest.raises(live.Failed, match=f"card 2.*{fails}"):
            live.boot_check(booted)
    else:
        assert live.boot_check(booted).endswith("in use: none")


def test_a_card_that_is_only_said_to_be_used(booted, monkeypatch):
    booted.doing[2] = "used"  # because no sample can be taken, for example
    monkeypatch.setattr(booted, "on_gpu", lambda n: set() if n == 2 else {5})
    with pytest.raises(live.Failed, match="card 2 counts as used: why"):
        live.boot_check(booted)


@pytest.mark.parametrize("installed, odd", [(range(5), 4), (range(3), 3)])
def test_cards_that_only_one_side_knows(booted, monkeypatch, installed, odd):
    monkeypatch.setattr(booted, "lock_files", lambda: set(installed))
    with pytest.raises(live.Failed, match=f"same cards: card {odd}"):
        live.boot_check(booted)


def test_a_unit_that_did_not_come_back(booted, system):
    system.units["wangcoin-market.timer"] = "inactive"
    with pytest.raises(live.Failed, match="timer has not come back"):
        live.boot_check(booted)


@pytest.mark.parametrize("boot", [{"id": BOOT}, {"until": 0}])
def test_a_boot_check_that_makes_no_sense(booted, boot):
    booted.boot |= boot
    with pytest.raises(live.Skipped):
        live.boot_check(booted)


def test_no_boot_check_beside_the_nightly_upgrade(booted, monkeypatch):
    monkeypatch.setattr(booted, "nightly_near", lambda seconds: "it comes")
    with pytest.raises(live.Skipped, match="it comes"):
        live.boot_check(booted)


def test_a_boot_check_that_is_killed_is_undone(system, monkeypatch):
    before = tree(system)
    assert live.main(["boot", "prepare"]) == 0
    guardians = len(system.called("systemd-run --user "))
    monkeypatch.setattr(
        live, "boot_check", lambda run: os.kill(os.getpid(), signal.SIGKILL)
    )
    child = in_a_child(lambda: live.main(["boot", "check"]))
    assert os.waitpid(child, 0)[1] == signal.SIGKILL
    assert live.main(["undo"]) == 0  # as its guardian does
    assert tree(system) == before and not live.saved_file().exists()
    # Without the kill, to see that it starts one.
    monkeypatch.setattr(live, "boot_check", lambda run: None)
    assert live.main(["boot", "prepare"]) == live.main(["boot", "check"]) == 0
    assert len(system.called("systemd-run --user ")) == guardians + 2


def test_a_good_boot_that_cannot_be_undone_has_not_passed(system, monkeypatch):
    monkeypatch.setattr(live, "boot_check", lambda run: "fine")
    assert live.main(["boot", "prepare"]) == 0
    system.refuse["pkill"] = (3, "no")
    assert live.main(["boot", "check"]) == 1
    row = results(system)["boot"]
    assert row["result"] == "FAIL" and "undone" in row["why"]


def test_boot_prepare_and_check(system, monkeypatch, capsys):
    before = tree(system)
    assert live.main(["boot", "check"]) == 2
    assert live.main(["boot", "prepare"]) == 0
    p = system.p.state
    start = str(live.OPT / "bin/wangcoin-start")  # sudo has a PATH of its own
    assert (p / "live-test").exists() and system.called(start)
    assert (
        len(system.called("systemd-run --user ")) == 1
    )  # until the notes are complete
    decision = json.loads((p / "money/decision.json").read_text())
    assert decision["profile"] == "fake" and decision["cards"] is None
    assert decision["until"] - system.clock.time() == pytest.approx(4 * 3600, abs=90)
    assert not any(live.UNITS.rglob("*.conf"))  # the usual ten minutes
    assert live.main(["run", "evict-1"]) == 2  # it would undo the preparation
    assert (p / "live-test").exists()
    assert live.main(["boot", "check"]) == 0  # without a reboot
    assert "SKIP" in capsys.readouterr().out and tree(system) == before
    assert len(system.called("pkill ")) == 1  # it is cleaned up once
    assert system.at_boot == set()
    assert system.units["wangcoin-market.timer"] == "inactive"


def test_an_interrupted_boot_prepare_is_undone(system, monkeypatch):
    before = tree(system)
    system.refuse["wangcoin-start"] = (1, "no")
    assert live.main(["boot", "prepare"]) == 2
    assert tree(system) == before and not live.saved_file().exists()


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_during_boot_prepare(system, monkeypatch, number):
    before = tree(system)
    real = system.answer

    def answer(words, text):
        if words[0].endswith("/wangcoin-start"):
            os.kill(os.getpid(), number)
        return real(words, text)

    system.answer = answer
    assert live.main(["boot", "prepare"]) == 128 + number
    assert tree(system) == before and not live.saved_file().exists()


def test_a_signal_during_the_last_cleanup_shows_in_the_status(system, monkeypatch):
    patch_case(monkeypatch, "evict-1", lambda run: None)
    real = live.Live.restore_units

    def restore_units(run):
        os.kill(os.getpid(), signal.SIGTERM)
        real(run)

    before = tree(system)
    monkeypatch.setattr(live.Live, "restore_units", restore_units)
    assert live.main(["run", "evict-1"]) == 143 and tree(system) == before


def test_a_root_command_has_a_limit_of_its_own(monkeypatch):
    seen = []
    monkeypatch.setattr(live, "run", lambda *a, **k: seen.append((a, k)))
    live.root("install.py", "install", seconds=300, ok=None)
    assert seen == [
        ((*live.SUDO, 300, "install.py", "install"), {"seconds": 345, "ok": None})
    ]
    assert live.SUDO[:3] == ("sudo", "-n", "timeout")


def test_cleanup_waits_for_root_commands_of_a_killed_run(real):
    child = subprocess.Popen(["sh", "-c", "sleep 1; :", *live.SUDO])
    begin = time.monotonic()
    live.Live.settle(SimpleNamespace())
    assert time.monotonic() - begin > 0.8
    assert child.wait(5) == 0
