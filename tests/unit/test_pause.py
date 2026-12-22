"""wangcoin-pause and wangcoin-resume, with stand-ins for systemd and gpu-yield."""

import fcntl
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[2] / "src/bin"
LOG = '#!/bin/sh\necho "${0##*/} $*" >>"$LOG"\n'
UUIDS = [f"GPU-{letter * 8}-0" for letter in "ab"]


SYSTEMD_RUN = """
for word; do case $word in --unit=*) unit=${word#--unit=} ;; esac; done
sleep "${LATE:-0}"
[ "$RUN" = no ] || touch "$ACTIVE/$unit"
while [ -n "$SLOW" ] && [ -e "$ACTIVE/$unit" ]; do sleep 0.05; done
[ -z "$RUN" ]
"""
SYSTEMCTL = """
for last; do :; done
case "$*" in
*show*) [ -n "$NO_BUS" ] || { [ -e "$ACTIVE/$last" ] && echo active || echo inactive; } ;;
*stop*) shift 2; [ -n "$STUCK" ] || (cd "$ACTIVE" && rm -f -- "$@") ;;
*list-units*) [ -z "$NO_BUS" ] || exit 1
    for file in "$ACTIVE"/$last; do
        [ ! -e "$file" ] || echo "${file##*/} loaded active running x"
    done ;;
esac
"""


class Host:
    """In `active` is a file for each service of a pause."""

    def __init__(self, tmp: Path):
        self.tmp, self.active = tmp, tmp / "active"
        self.active.mkdir()
        self.tool("gpu-yield", "")
        self.tool("systemd-run", SYSTEMD_RUN)
        self.tool("systemctl", SYSTEMCTL)
        self.installed, self.etc = tmp / "var/lib/wangcoin", tmp / "etc/wangcoin"
        self.installed.mkdir(parents=True)
        self.etc.mkdir(parents=True)
        text = f'{{"user": "x",\n "gpu_yield": "{tmp}/gpu-yield",\n "y": "z"}}\n'
        (self.etc / "host.json").write_text(text)

    def argv(self, name: str, *args: str) -> list[str]:
        """A copy with its paths below `tmp`."""
        text = (BIN / name).read_text()
        for path in ("/var/lib/", "/etc/", "/sys/fs/"):
            text = text.replace(path, f"{self.tmp}{path}")
        (self.tmp / f"{name}.copy").write_text(text)
        return ["/bin/sh", str(self.tmp / f"{name}.copy"), *args]

    def pauses(self) -> list[str]:
        return sorted(
            re.sub(r"\d{19}", "N", file.name) for file in self.active.iterdir()
        )

    def tool(self, name: str, text: str):
        (self.tmp / name).write_text(LOG + text)
        (self.tmp / name).chmod(0o755)

    def env(self, **more: str) -> dict:
        (self.tmp / "log").write_text("")
        own = {"PATH": f"{self.tmp}:/usr/bin:/bin", "LOG": f"{self.tmp}/log"}
        own |= {"ACTIVE": str(self.active), "XDG_RUNTIME_DIR": str(self.tmp)}
        return own | more

    def run(self, name: str, *args: str, limit: float = 20, **env: str):
        return subprocess.run(
            self.argv(name, *args),
            env=self.env(**env),
            capture_output=True,
            text=True,
            timeout=limit,
        )

    def log(self) -> list[str]:
        text = (self.tmp / "log").read_text().replace(f"{self.tmp}/", "")
        return re.sub(r"\d{19}", "N", text).splitlines()


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@pytest.mark.parametrize("cards", [[], UUIDS])
def test_pause(host, cards):
    done = host.run("wangcoin-pause", "my-project", "8h", *cards)
    named = ",".join(cards) or "all"
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == (
        f"no miner on {named} for 8h, or until: wangcoin-resume my-project\n"
    )
    unit = "wangcoin-pause-my-project.N.service"
    assert host.log() == [
        f"systemd-run --user --quiet --collect --unit={unit} --service-type=notify "
        "--property=NotifyAccess=all --expand-environment=no "
        f"gpu-yield --cards {named} -- "
        'sh -c sleep "$1" & sleep 0.1; kill -0 $! && { systemd-notify --ready; wait; } '
        "sh 8h",
    ]
    assert host.pauses() == [unit]


def test_a_second_pause_does_not_shorten_the_first(host):
    """Several launchers of one project use the same name."""
    for time_ in ("8h", "1h"):
        assert host.run("wangcoin-pause", "a", time_).returncode == 0
    assert host.pauses() == ["wangcoin-pause-a.N.service"] * 2


@pytest.mark.parametrize("how", [{"SLOW": "yes"}, {"LATE": "1"}])
def test_a_pause_that_is_interrupted_while_it_begins_ends(host, how):
    """Its caller has seen a failure, and will not end it. LATE: systemd-run has yet to
    ask for the service."""
    argv = host.argv("wangcoin-pause", "a", "1h")
    child = subprocess.Popen(argv, env=host.env(**how))
    end = time.monotonic() + 5
    while time.monotonic() < end and not host.log():
        time.sleep(0.02)
    time.sleep(0.3)
    child.send_signal(signal.SIGTERM)
    begin = time.monotonic()
    assert child.wait(5) == 76 and time.monotonic() - begin < 2
    assert host.pauses() == [] and "systemd-run" in host.log()[0]


def test_an_interrupted_pause_that_cannot_be_ended_says_so(host):
    argv = host.argv("wangcoin-pause", "a", "1h")
    env = host.env(LATE="1", STUCK="yes")
    child = subprocess.Popen(argv, env=env, stderr=subprocess.PIPE, text=True)
    time.sleep(0.5)
    child.send_signal(signal.SIGTERM)
    assert "wangcoin-resume a" in child.communicate(timeout=5)[1]
    assert child.returncode == 76


def test_without_wangcoin_there_is_nothing_to_pause(host):
    """The commands can still be there while it is removed."""
    host.installed.rmdir()
    done = host.run("wangcoin-pause", "a", "1h")
    assert done.returncode == 0 and "not installed" in done.stdout and host.log() == []
    (host.tmp / "sys/fs/cgroup/wangcoin.slice").mkdir(parents=True)  # or are there?
    assert host.run("wangcoin-pause", "a", "1h").returncode == 0 and host.log()


@pytest.mark.parametrize("text", [None, "{}", '{"gpu_yield": "/none"}'])
def test_without_gpu_yield(host, text):
    file = host.etc / "host.json"
    file.unlink() if text is None else file.write_text(text)
    done = host.run("wangcoin-pause", "a", "1h")
    assert done.returncode == 76 and "no gpu-yield" in done.stderr and host.log() == []


@pytest.mark.parametrize("time", ["30s", "604800s", "90m", "168h", "7d"])
def test_times(host, time):
    assert host.run("wangcoin-pause", "a", time).returncode == 0


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["a"],
        ["", "1h"],
        ["A b", "1h"],
        ["../a", "1h"],
        ["a" * 101, "1h"],
        ["a", "1"],
        ["a", "0h"],
        ["a", "infinity"],
        ["a", "8d"],
        ["a", "169h"],
        ["a", "604801s"],
        ["a", "9" * 30 + "s"],
        ["a", "1h x"],
        ["a", "1h\n2h"],
        ["a", "-1h"],
        ["a", "1h", "0"],
        ["a", "1h", "GPU-a b"],
        ["a", "1h", ""],
        ["a", "1h", "GPU-abc,"],
        ["a", "1h", "GPU-abc,GPU-def"],
        ["--help"],
    ],
)
def test_wrong_usage_changes_nothing(host, args):
    done = host.run("wangcoin-pause", *args)
    assert done.returncode == 64 and done.stderr.startswith("usage: wangcoin-pause")
    assert "Exit status" in done.stderr and host.log() == []


@pytest.mark.parametrize("run", ["no", "began, but the answer was lost"])
def test_a_pause_that_fails_leaves_nothing_behind(host, run):
    """The caller must not believe that the GPU is free."""
    done = host.run("wangcoin-pause", "a", "1h", RUN=run)
    assert done.returncode == 76 and done.stdout == "" and "journalctl" in done.stderr
    assert host.pauses() == [] and "may be on" not in done.stderr


def test_a_failed_pause_that_cannot_be_ended_says_so(host):
    done = host.run("wangcoin-pause", "a", "1h", RUN="answer lost", STUCK="yes")
    assert done.returncode == 76 and "wangcoin-resume a" in done.stderr


def test_a_failed_pause_when_nobody_can_tell(host):
    done = host.run("wangcoin-pause", "a", "1h", RUN="no", NO_BUS="yes")
    assert done.returncode == 76 and "wangcoin-resume a" in done.stderr


@pytest.mark.parametrize(
    "args", [["wangcoin-pause", "a", "1h"], ["wangcoin-resume", "a"]]
)
def test_one_at_a_time(host, args):
    with open(host.tmp / "wangcoin-pause.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(subprocess.TimeoutExpired):
            host.run(*args, limit=0.5)
    assert host.log() == []


def test_a_lock_file_that_cannot_be_opened(host):
    (host.tmp / "wangcoin-pause.lock").mkdir()
    assert host.run("wangcoin-pause", "a", "1h").returncode == 76
    assert host.run("wangcoin-resume", "a").returncode == 1
    assert host.log() == []


def test_without_a_runtime_folder(host):
    done = host.run("wangcoin-pause", "a", "1h", XDG_RUNTIME_DIR="/nowhere")
    assert done.returncode == 76 and "/nowhere" in done.stderr and host.log() == []
    done = host.run("wangcoin-resume", "a", XDG_RUNTIME_DIR="/nowhere")
    assert done.returncode == 1 and host.log() == []


def test_resume(host):
    for name in ("a", "a", "a-b", "b"):
        host.run("wangcoin-pause", name, "1h")
    done = host.run("wangcoin-resume", "a")
    assert done.returncode == 0 and "has ended" in done.stdout
    assert host.pauses() == [f"wangcoin-pause-{x}.N.service" for x in ("a-b", "b")]
    done = host.run("wangcoin-resume", "a")
    assert done.returncode == 1 and "no pause named a" in done.stderr


def test_resume_lists_the_pauses(host):
    done = host.run("wangcoin-resume")
    assert (done.returncode, done.stdout) == (0, "")
    for name in ("b", "a-b", "b"):
        host.run("wangcoin-pause", name, "1h")
    done = host.run("wangcoin-resume")
    assert (done.returncode, done.stdout) == (0, "a-b\nb\n")
    assert host.run("wangcoin-resume", NO_BUS="yes").returncode == 1


@pytest.mark.parametrize(
    "args", [["*"], ["a b"], ["A"], [""], ["a", ""], ["a"] * 10, ["a" * 101]]
)
def test_resume_with_wrong_usage(host, args):
    done = host.run("wangcoin-resume", *args)
    assert done.returncode == 64 and done.stderr.startswith("usage:")
    assert host.log() == []
