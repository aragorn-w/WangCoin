"""wangcoin-pause and wangcoin-resume, with stand-ins for systemd and gpu-yield."""

import fcntl
import os
import pwd
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[2] / "src/bin"
LOG = '#!/bin/sh\necho "${0##*/} $*" >>"$LOG"\n'
UUIDS = [f"GPU-{letter * 8}-0" for letter in "ab"]


class Host:
    """`active` stands for the service of a pause."""

    def __init__(self, tmp: Path):
        self.tmp, self.active = tmp, tmp / "active"
        self.tool("gpu-yield", "")
        self.tool("systemd-run", '[ "$RUN" = no ] || touch "$ACTIVE"\n[ -z "$RUN" ]\n')
        self.tool(
            "systemctl",
            'case "$*" in\n'
            '*show*) [ -n "$NO_BUS" ] || { [ -e "$ACTIVE" ] && echo active || '
            "echo inactive; } ;;\n"
            '*stop*) [ -n "$STUCK" ] || rm -f "$ACTIVE" ;;\n'
            '*list-units*) [ -z "$NO_BUS" ] || exit 1; [ -n "$NONE" ] || '
            "printf 'wangcoin-pause-%s.service loaded active\\n' a b ;;\n"
            "esac\n",
        )

    def tool(self, name: str, text: str):
        (self.tmp / name).write_text(LOG + text)
        (self.tmp / name).chmod(0o755)

    def run(self, name: str, *args: str, limit: float = 20, **env: str):
        (self.tmp / "log").write_text("")
        own = {"PATH": f"{self.tmp}:/usr/bin:/bin", "LOG": f"{self.tmp}/log"}
        own |= {"HOME": str(self.tmp), "ACTIVE": str(self.active)}
        own |= {"XDG_RUNTIME_DIR": str(self.tmp)}
        argv = [str(BIN / name), *args]
        return subprocess.run(
            argv, env=own | env, capture_output=True, text=True, timeout=limit
        )

    def log(self) -> list[str]:
        text = (self.tmp / "log").read_text().replace(f"{self.tmp}/", "")
        return text.splitlines()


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
    unit = "wangcoin-pause-my-project.service"
    assert host.log() == [
        f"systemctl --user stop {unit}",
        f"systemd-run --user --quiet --collect --unit={unit} --service-type=notify "
        "--property=NotifyAccess=all --expand-environment=no "
        f"gpu-yield --cards {named} -- "
        'sh -c sleep "$1" & sleep 0.1; kill -0 $! && { systemd-notify --ready; wait; } '
        "sh 8h",
    ]
    assert host.active.exists()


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
    assert not host.active.exists() and "may be on" not in done.stderr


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


def test_resume_ends_a_pause_that_is_still_beginning(host):
    host.active.write_text("")
    host.tool("systemctl", 'case "$*" in *show*) echo activating ;; esac\n')
    assert host.run("wangcoin-resume", "a").returncode == 0
    assert host.log()[-1] == "systemctl --user stop wangcoin-pause-a.service"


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


def test_without_a_home(host):
    """As from cron: it finds the home folder all the same."""
    (host.tmp / "gpu-yield").unlink()
    host.run("wangcoin-pause", "a", "1h", HOME="")
    home = pwd.getpwuid(os.getuid()).pw_dir
    assert f"{home}/.local/bin/gpu-yield --cards all" in host.log()[1]


def test_resume(host):
    host.run("wangcoin-pause", "a", "1h")
    done = host.run("wangcoin-resume", "a")
    assert done.returncode == 0 and "has ended" in done.stdout
    assert not host.active.exists()
    done = host.run("wangcoin-resume", "a")
    assert done.returncode == 1 and "no pause named a" in done.stderr


def test_resume_lists_the_pauses(host):
    done = host.run("wangcoin-resume")
    assert (done.returncode, done.stdout) == (0, "a\nb\n")
    done = host.run("wangcoin-resume", NONE="yes")
    assert (done.returncode, done.stdout) == (0, "")
    assert host.run("wangcoin-resume", NO_BUS="yes").returncode == 1


@pytest.mark.parametrize(
    "args", [["*"], ["a b"], ["A"], [""], ["a", ""], ["a"] * 10, ["a" * 101]]
)
def test_resume_with_wrong_usage(host, args):
    done = host.run("wangcoin-resume", *args)
    assert done.returncode == 64 and done.stderr.startswith("usage:")
    assert host.log() == []
