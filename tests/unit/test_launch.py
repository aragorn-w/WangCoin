"""launch in a folder that stands in for its sandbox: what a permit runs, and refusals."""

import os
import subprocess
from pathlib import Path

import pytest

from conftest import uuid

LAUNCH = Path(__file__).resolve().parents[2] / "src/bin/launch"
MINOR = 2
ME = uuid("a")  # the card with that minor in conftest
DRIVER = "600.10"

# Stands in for gputest and for a miner: prints its name and its arguments.
PROGRAM = """#!/bin/sh
printf '%s' "${0##*/}"
[ $# = 0 ] || printf ' [%s]' "$@"
echo
[ "$1" != wipe ] || exit "${WIPE_EXIT:-0}"
"""


class Card:
    """The paths that the miner unit gives the launcher of card 2; all is well there."""

    def __init__(self, host):
        self.host = host
        self.root = host.root / "sandbox"
        self.opt = self.root / "opt/wangcoin"
        self.gpu_lib = self.root / f"usr/lib/x86_64-linux-gnu/libcuda.so.{DRIVER}"
        self.miner = self.opt / "miners/fake-1/miner"
        self.holds = self.link("holds", host.paths.state / f"holds/{MINOR}")
        self.permit = self.link("permit", host.paths.run / f"permit/{MINOR}")
        self.records = self.link("residue", host.paths.state / "state/residue")
        self.version = self.link("sys/module/nvidia/version", host.paths.driver)
        self.link("proc/driver/nvidia/gpus", host.paths.gpus)
        self.gpu_lib.parent.mkdir(parents=True)
        self.gpu_lib.touch()
        for program in (self.opt / "bin/gputest", self.miner):
            program.parent.mkdir(parents=True)
            program.write_text(PROGRAM)
            program.chmod(0o755)
        self.profile("fake", f"{self.miner}\nmine\n")
        self.record(f"{ME} {DRIVER} clean\n")
        self.permit.write_text("mine fake\n")

    def link(self, name: str, target: Path) -> Path:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).symlink_to(target)
        return target

    def record(self, text: str) -> None:
        (self.records / str(MINOR)).write_text(text)

    def profile(self, name: str, argv: str) -> None:
        folder = self.opt / "profiles" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "argv").write_text(argv)

    def run(self, **env) -> subprocess.CompletedProcess:
        # No PATH: the sandbox has no other program, so launch may use builtins only.
        env = {"ROOT": str(self.root), "PATH": "/nonexistent", **env}
        return subprocess.run(
            [LAUNCH, str(MINOR)], env=env, capture_output=True, text=True, timeout=10
        )

    def refuses(self, code: int, **env) -> str:
        """Asserts the exit code, one line that says why, and that no miner ran."""
        done = self.run(**env)
        assert done.returncode == code, done.stderr
        assert "miner" not in done.stdout
        assert done.stderr.count("\n") == 1
        assert done.stderr.startswith(f"launch: card {MINOR}: ")
        return done.stdout

    def runs(self, *lines: str, **env) -> None:
        done = self.run(**env)
        assert (done.returncode, done.stderr) == (0, "")
        assert done.stdout.splitlines() == list(lines)


@pytest.fixture
def card(host):
    return Card(host)


def test_mines(card):
    card.runs("miner [mine]")


# 76: reserved


def test_a_registration_refuses(card):
    hold = card.host.hold(MINOR)
    assert card.refuses(76) == ""
    hold.unlink()
    card.runs("miner [mine]")


def test_an_odd_or_broken_entry_refuses(card):
    (card.holds / "*").touch()
    card.refuses(76)
    (card.holds / "*").unlink()
    (card.holds / "x").symlink_to("nowhere")
    card.refuses(76)


def test_a_registration_being_written_is_ignored(card):
    (card.holds / ".tmp").touch()
    card.runs("miner [mine]")


@pytest.mark.parametrize("mode", [0o000, 0o300, 0o600])
def test_registrations_that_cannot_be_listed_refuse(card, mode):
    card.holds.chmod(mode)
    try:
        card.refuses(76)
    finally:
        card.holds.chmod(0o755)


def test_missing_folder_of_registrations_refuses(card):
    card.holds.rmdir()
    card.refuses(76)
    card.holds.touch(0o755)  # a file in its place
    card.refuses(76)


def test_a_registration_comes_first(card):
    card.host.hold(MINOR)
    card.permit.unlink()
    card.version.unlink()
    card.refuses(76)


def test_a_test_permit_does_not_get_past_a_registration(card):
    card.host.hold(MINOR)
    card.permit.write_text("test residue\n")
    assert card.refuses(76) == ""


# 77: no permit


@pytest.mark.parametrize(
    "text",
    ["", "\n", "mining fake\n", "testing\n", " \n"]
    + ["mine fake\ntest residue\n", "mine fake\nx", "mine fake\n\n"]
    + ["\nmine fake\n", "mine fake\n \t", " mine fake\n"],
)
def test_a_permit_for_nothing_refuses(card, text):
    card.permit.write_text(text)
    assert card.refuses(77) == ""


def test_missing_or_unreadable_permit_refuses(card):
    card.permit.chmod(0)
    card.refuses(77)
    card.permit.unlink()
    card.version.unlink()  # the permit is looked at before the driver
    card.refuses(77)


# 78: the loaded driver is not the installed one


@pytest.mark.parametrize("permit", ["mine fake\n", "test residue\n"])
def test_another_driver_loaded_than_installed(card, permit):
    card.permit.write_text(permit)
    card.version.write_text("600.20\n")
    assert card.refuses(78) == ""


def test_no_driver_loaded(card):
    card.gpu_lib.with_name("libcuda.so.").touch()
    card.version.write_text("\n")
    card.refuses(78)
    card.version.unlink()
    card.refuses(78)


# 79: no passed residue record


@pytest.mark.parametrize(
    "record",
    [
        "",
        f"{uuid('b')} {DRIVER} clean\n",
        f"{ME} 600.20 clean\n",
        f"{ME} {DRIVER} failed\n",
        f"{ME} {DRIVER}\n",
        f"{ME} {DRIVER} clean failed\n",
        f"{ME} {DRIVER} clean\n{ME} {DRIVER} failed\n",
        f"{ME} {DRIVER} clean\n \t",
        f"{ME} {DRIVER} clean \n",
        f"{ME} * clean\n",
        f" {DRIVER} clean\n",
    ],
)
def test_no_passed_record_for_this_card_and_driver(card, record):
    card.record(record)
    assert card.refuses(79) == ""


def test_missing_record(card):
    (card.records / str(MINOR)).unlink()
    card.refuses(79)


def test_a_card_that_the_driver_does_not_list(card):
    (card.host.paths.gpus / "0000:0a:00.0/information").write_text("GPU UUID: \t ?\n")
    card.record(f" {DRIVER} clean\n")
    card.refuses(79)


# 80: unknown profile


@pytest.mark.parametrize(
    "permit", ["mine\n", "mine other\n", "mine ../x\n", "mine FAKE\n", "mine fake x\n"]
)
def test_unknown_profile(card, permit):
    card.profile("../x", f"{card.miner}\n")  # each could be found if it were looked for
    card.profile("FAKE", f"{card.miner}\n")
    card.profile("fake x", f"{card.miner}\n")
    card.permit.write_text(permit)
    assert card.refuses(80) == ""


@pytest.mark.parametrize("argv", ["", "\n", "miner\nmine\n"])
def test_a_profile_without_a_program(card, argv):
    card.profile("fake", argv)
    assert card.refuses(80) == ""


# 81 and the wipe before mining


def test_wipes_before_mining(card):
    card.record(f"{ME} {DRIVER} wipe\n")
    card.runs("gputest [wipe]", "miner [mine]")
    assert card.refuses(81, WIPE_EXIT="1") == "gputest [wipe]\n"


# permits for tests


@pytest.mark.parametrize("record", [None, f"{ME} {DRIVER} failed\n"])
def test_the_residue_test_needs_no_record(card, record):
    (card.records / str(MINOR)).unlink()
    if record:
        card.record(record)
    card.permit.write_text("test residue --wipe\n")
    card.runs("gputest [residue] [--wipe]")


def test_a_test_permit_runs_gputest_only(card):
    card.permit.write_text("test mine fake *\n")
    card.runs("gputest [mine] [fake] [*]")
    card.permit.write_text("test\n")
    card.runs("gputest")


def test_a_mine_permit_cannot_run_gputest(card):
    card.permit.write_text("mine gputest residue\n")
    assert card.refuses(80) == ""
    card.permit.write_text("mine residue\n")
    assert card.refuses(80) == ""


# the miner's arguments


def test_arguments_arrive_unchanged(card):
    odd = ["two  words ", "", "\t*", "a\\nb\\", "'$HOME' `x` \"y\"", "-n", "@ADDRESS@"]
    card.profile("fake", "\n".join([str(card.miner), *odd, ""]))
    card.runs("miner " + " ".join(f"[{word}]" for word in odd))


def test_worker_name_is_the_card(card):
    card.profile("fake", f"{card.miner}\n--user\nx.@WORKER@\n@WORKER@,@WORKER@")
    card.runs("miner [--user] [x.w2] [w2,w2]")


def test_the_unit_calls_it_with_a_real_shell():
    assert LAUNCH.read_text().startswith("#!/bin/sh\n")
    assert os.access(LAUNCH, os.X_OK)
