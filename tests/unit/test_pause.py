"""wangcoin-pause and wangcoin-resume, with stand-ins for systemd and gpu-yield."""

import fcntl
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import GPUS, uuid

BIN = Path(__file__).resolve().parents[2] / "src/bin"
LOG = '#!/bin/sh\necho "${0##*/} $*" >>"$LOG"\n'
UUIDS = [uuid(letter) for letter in "ab"]  # the cards of this host
UNNAMED = "GPU-????????-????"  # a card after a boot, until something opens the GPUs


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
        self.gpus = tmp / "proc/driver/nvidia/gpus"
        self.driver(*UUIDS)

    def driver(self, *names: str):
        """What the NVIDIA driver calls its cards: a file for each."""
        shutil.rmtree(self.gpus, ignore_errors=True)
        for slot, name in zip(GPUS, names, strict=False):
            folder = self.gpus / f"{slot}.0"
            folder.mkdir(parents=True)
            (folder / "information").write_text(
                f"Model: \t\t NVIDIA GeForce RTX 3090\nGPU UUID: \t {name}\n"
                f"Bus Location: \t {slot}.0\nGPU Excluded:\t No\n"
            )

    def argv(self, name: str, *args: str) -> list[str]:
        """A copy with its paths below `tmp`."""
        text = (BIN / name).read_text()
        for path in ("/var/lib/", "/etc/", "/sys/fs/", "/proc/driver/"):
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


@pytest.mark.parametrize("cards", [[], UUIDS, [UUIDS[0]], [UUIDS[1]]])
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


@pytest.mark.parametrize(
    "cards",
    [
        ["GPU-five"],
        [uuid("e")],
        [UUIDS[0], uuid("e")],
        [uuid("e"), UUIDS[0]],
        [UUIDS[0][:12]],
        [UUIDS[0].upper()],
    ],
)
def test_a_card_that_is_not_of_this_host_is_refused(host, cards):
    """Before anything is looked up or begun: such a pause would count for every card.
    The shell does it alone: all that it could run here are stand-ins, which log."""
    (host.etc / "host.json").unlink()
    host.tool("python3", "")
    wrong = next(card for card in cards if card not in UUIDS)
    done = host.run("wangcoin-pause", "a", "1h", *cards, PATH=str(host.tmp))
    assert (done.returncode, done.stdout) == (64, "")
    assert done.stderr == (
        f"wangcoin-pause: {wrong} is not the whole UUID of a card of this host. "
        f"The driver knows: {' '.join(UUIDS)}\n"
    )
    assert host.log() == [] and host.pauses() == []
    assert not (host.tmp / "wangcoin-pause.lock").exists()


def test_the_only_card_of_a_host_is_all_that_the_driver_knows(host):
    """Blanks and tabs after its name are not of the name: cards.py drops them too."""
    host.driver(f"{UUIDS[0]} \t ")
    done = host.run("wangcoin-pause", "a", "1h", uuid("e"))
    assert (done.returncode, done.stdout) == (64, "")
    assert done.stderr == (
        f"wangcoin-pause: {uuid('e')} is not the whole UUID of a card of this host. "
        f"The driver knows: {UUIDS[0]}\n"
    )
    assert host.log() == [] and host.pauses() == []


def believed(host, card=UUIDS[1]):
    """The pause is made for the card as it was named, with a note."""
    done = host.run("wangcoin-pause", "a", "1h", card)
    assert (done.returncode, done.stderr) == (
        0,
        "wangcoin-pause: the driver does not name every card yet, so this pause may "
        "count for all cards\n",
    )
    assert done.stdout == f"no miner on {card} for 1h, or until: wangcoin-resume a\n"
    assert f"gpu-yield --cards {card} -- " in host.log()[0]
    assert host.pauses() == ["wangcoin-pause-a.N.service"]


@pytest.mark.parametrize(
    "names",
    [
        [UNNAMED, UNNAMED],
        [UUIDS[0], UNNAMED],
        [UNNAMED, UUIDS[0]],
        [],
        [UUIDS[0], f"{UUIDS[1]} {uuid('c')}"],  # two words
        [UUIDS[0], UUIDS[1][:-1]],  # too short
        [UUIDS[0], uuid("g")],  # not hexadecimal
        [UUIDS[0], UUIDS[1].upper()],  # capital letters
        [UUIDS[0], "GPU-????????-????-????-????-????????????"],  # as long as a UUID
    ],
)
def test_a_card_is_believed_while_the_driver_does_not_name_every_card(host, names):
    """Then nobody can tell whose name it is. Only one whole UUID is a name."""
    host.driver(*names)
    believed(host)


@pytest.mark.parametrize("names", [[UUIDS[0], UNNAMED], [UNNAMED, UUIDS[0]]])
def test_the_note_is_also_made_for_a_card_that_the_driver_names(host, names):
    """While the driver does not name every card, it comes whatever card is named."""
    host.driver(*names)
    believed(host, UUIDS[0])


def test_any_name_is_believed_while_the_driver_does_not_name_every_card(host):
    """As before this check was there: nobody can tell that it is no card."""
    host.driver(UUIDS[0], UNNAMED)
    believed(host, "GPU-five")


def test_the_note_is_made_once_however_many_cards_are_named(host):
    host.driver(UUIDS[0], UNNAMED)
    done = host.run("wangcoin-pause", "a", "1h", *UUIDS)
    assert done.returncode == 0 and done.stderr.count("\n") == 1
    assert "does not name every card yet" in done.stderr
    assert f"gpu-yield --cards {','.join(UUIDS)} -- " in host.log()[0]


@pytest.mark.parametrize(
    "how",
    [
        "no file",
        "no line",
        "two blanks",
        pytest.param(
            "mode 0",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads it"),
        ),
    ],
)
def test_a_card_whose_file_does_not_say_its_name_is_not_named(host, how):
    """The other card is named, and this file named the card of the pause."""
    file = host.gpus / f"{list(GPUS)[1]}.0/information"
    if how == "no file":
        file.unlink()
    elif how == "no line":
        file.write_text("Model: \t\t NVIDIA GeForce RTX 3090\n")
    elif how == "two blanks":  # cards.py does not find such a line either
        file.write_text(f"GPU  UUID: {UUIDS[1]}\n")
    else:
        file.chmod(0)
    believed(host)


def test_a_name_right_after_the_colon_is_a_name(host):
    """cards.py finds it too. So every card is named, and another one is refused."""
    file = host.gpus / f"{list(GPUS)[1]}.0/information"
    file.write_text(f"GPU UUID:{UUIDS[1]}\n")
    done = host.run("wangcoin-pause", "a", "1h", uuid("e"))
    assert done.returncode == 64 and host.log() == []
    assert done.stderr.endswith(f"The driver knows: {' '.join(UUIDS)}\n")


def test_a_name_on_a_last_line_without_a_newline_is_a_name(host):
    """cards.py finds it too. So every card is named, and another one is refused."""
    file = host.gpus / f"{list(GPUS)[1]}.0/information"
    file.write_text(f"Model: \t\t NVIDIA GeForce RTX 3090\nGPU UUID: \t {UUIDS[1]}")
    done = host.run("wangcoin-pause", "a", "1h", uuid("e"))
    assert done.returncode == 64 and host.log() == []
    assert done.stderr.endswith(f"The driver knows: {' '.join(UUIDS)}\n")


def a_card_whose_file_never_opens(host):
    """One more card. Nobody writes to its file, so a script that opens it hangs."""
    folder = host.gpus / f"{list(GPUS)[-1]}.0"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "information")


@pytest.mark.parametrize("names", [UUIDS, [UNNAMED, UNNAMED], [UUIDS[0], UNNAMED], []])
def test_without_cards_it_does_not_matter_what_the_driver_names(host, names):
    """Its files are not even opened."""
    host.driver(*names)
    a_card_whose_file_never_opens(host)
    done = host.run("wangcoin-pause", "a", "1h")
    assert (done.returncode, done.stderr) == (0, "")
    assert "gpu-yield --cards all -- " in host.log()[0]


def test_without_cards_nothing_is_said_where_the_driver_lists_no_card(host):
    """Not one card folder: the pause is made for all cards, as ever."""
    host.driver()
    assert not host.gpus.exists()
    done = host.run("wangcoin-pause", "a", "1h")
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == "no miner on all for 1h, or until: wangcoin-resume a\n"
    assert "gpu-yield --cards all -- " in host.log()[0]


@pytest.mark.parametrize("names", [UUIDS, [UNNAMED, UNNAMED]])
def test_without_wangcoin_no_card_is_refused(host, names):
    """Nor is anything said about the cards, or begun, or a driver's file opened."""
    host.installed.rmdir()
    host.driver(*names)
    a_card_whose_file_never_opens(host)
    done = host.run("wangcoin-pause", "a", "1h", "GPU-five")
    assert (done.returncode, done.stderr) == (0, "")
    assert "not installed" in done.stdout and host.log() == []
    assert not (host.tmp / "wangcoin-pause.lock").exists()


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
    assert (
        "Once the NVIDIA driver names every card, one that it does not list is refused; "
        "before that, as after a boot, the pause is made, with a note that it may count "
        "for all cards."
    ) in " ".join(done.stderr.split())
    assert "A card is named by its whole UUID." in done.stderr
    last = done.stderr.splitlines()[-1]
    assert last.startswith("Exit status") and "64 wrong usage or no such card" in last
    assert host.log() == []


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
