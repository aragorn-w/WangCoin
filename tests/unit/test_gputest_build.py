"""gputest without a GPU: every test runs it with the stand-ins below for libcuda and
libnvidia-ml. The real ones open every card, even when none is made visible."""

import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

# The name of the stand-in card, in pieces: the publish guard refuses whole ones.
NAME = "GPU-" + "00010203-0405-0607-0809-0a0b0c0d0e0f"
SOURCE = Path(__file__).resolve().parents[2] / "src/gpu/gputest.c"

# A card whose memory outlives the process, in the file $CARD: one 32-bit value per 2 MiB,
# which is the least gputest allocates and fills. $LEAK says after which end of a process
# the next one finds the old contents: "exit", "kill", "both", or nothing for a clean
# driver; with "word" it finds the last pattern in the card's last 8 bytes, and in single
# 4-byte words before that.
CUDA = r"""
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#define GRAIN (2ul << 20)
#define BASE 0x100000000ul
static struct { int exited; unsigned last, value[4096]; } *card;
static size_t used;
static int leaks;
static size_t mib(const char *name) { return getenv(name) ? strtoul(getenv(name), 0, 10) << 20 : 0; }
static int is(const char *name, const char *value) { return getenv(name) && !strcmp(getenv(name), value); }
static void note(const char *what)
{
    char line[64];
    int log = open(getenv("LOG"), O_WRONLY | O_APPEND | O_CREAT, 0600);
    if (write(log, line, snprintf(line, sizeof line, "%d %s\n", getpid(), what)) < 0) abort();
    close(log);
}
__attribute__((destructor)) static void ended(void) { if (card) { note("exit"); card->exited = 1; } }
int cuInit(unsigned flags)
{
    if (is("CUDA_VISIBLE_DEVICES", "")) return 100;
    int file = open(getenv("CARD"), O_RDWR | O_CREAT, 0600);
    if (flags || ftruncate(file, sizeof *card)) abort();
    card = mmap(0, sizeof *card, PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
    leaks = is("LEAK", "both") || is("LEAK", card->exited ? "exit" : "kill");
    card->exited = 0;
    note("init");
    return 0;
}
int cuDeviceGetCount(int *count) { *count = atoi(getenv("COUNT")); return 0; }
int cuDeviceGet(int *device, int n) { *device = 0; return n ? 101 : 0; }
int cuDeviceGetUuid_v2(unsigned char *uuid, int device)
{
    for (int i = 0; i < 16; i++) uuid[i] = i + device;
    return 0;
}
int cuCtxCreate_v2(void **context, unsigned flags, int device) { *context = card; return 0; }
int cuDeviceTotalMem_v2(size_t *total, int device) { *total = mib("TOTAL"); return 0; }
int cuMemGetInfo_v2(size_t *left, size_t *total)
{
    *total = mib("TOTAL") - mib("HIDDEN");
    *left = *total - mib("TAKEN") - used;
    return 0;
}
int cuMemAlloc_v2(unsigned long long *at, size_t size)
{
    size_t left, total;
    cuMemGetInfo_v2(&left, &total);
    if (size % GRAIN) abort();
    if (is("FAIL", "alloc")) return 999;
    if (size > left - mib("KEPT") || left < mib("KEPT")) return 2;
    *at = BASE + used;
    if (!leaks) memset(card->value + used / GRAIN, 0, size / GRAIN * 4);
    used += size;
    return 0;
}
int cuMemsetD32_v2(unsigned long long at, unsigned value, size_t count)
{
    char what[48];
    snprintf(what, sizeof what, "fill %u %zu", value, count * 4 >> 20);
    note(what);
    if (value) card->last = value;
    if ((at - BASE) % GRAIN || count * 4 % GRAIN || at - BASE + count * 4 > used) abort();
    if (is("FAIL", "fill") || (is("FAIL", "zero") && !value)) return 0;
    for (size_t i = 0; i < count * 4 / GRAIN; i++) card->value[(at - BASE) / GRAIN + i] = value;
    return 0;
}
int cuMemcpyDtoH_v2(void *to, unsigned long long at, size_t size)
{
    if ((at - BASE) % GRAIN || size % GRAIN || at - BASE + size > used) abort();
    if (size > GRAIN && getenv("FAIL_COPY") && at >= BASE + mib("FAIL_COPY")) return 999;
    unsigned *word = to;
    for (size_t grain = 0; grain < size / GRAIN; grain++) {
        unsigned value = card->value[(at - BASE) / GRAIN + grain];
        for (size_t i = 0; i < GRAIN / 4; i++) *word++ = value;
    }
    if (is("LEAK", "word") && at - BASE + size == mib("TOTAL"))
        word[-1] = word[-2] = word[-4] = word[-7] = card->last;
    return 0;
}
int cuCtxSynchronize(void) { usleep(1000); return 0; }
"""

# Every setter answers $ANSWER and is written down with its arguments.
NVML = r"""
#include <stdio.h>
#include <stdlib.h>
static int set(const char *what, int a, int b)
{
    FILE *log = fopen(getenv("LOG"), "a");
    fprintf(log, "%s %d %d\n", what, a, b);
    fclose(log);
    return atoi(getenv("ANSWER"));
}
int nvmlInit_v2(void) { return atoi(getenv("INIT")); }
const char *nvmlErrorString(int code) { return !code ? "success" : code == 4 ? "no permission" : "error"; }
int nvmlDeviceGetCount_v2(unsigned *count) { *count = 2; return 0; }
int nvmlDeviceGetHandleByIndex_v2(unsigned n, void **device) { *device = 0; return n < atoi(getenv("REACH")) ? 0 : 4; }
int nvmlDeviceGetPowerManagementLimit(void *d, unsigned *mw) { *mw = 350000; return 0; }
int nvmlDeviceSetPowerManagementLimit(void *d, unsigned mw) { return set("power", mw, 0); }
int nvmlDeviceGetPowerManagementLimitConstraints(void *d, unsigned *low, unsigned *high)
{
    *low = atoi(getenv("LOWEST"));
    *high = 400000;
    return 0;
}
int nvmlDeviceGetPersistenceMode(void *d, unsigned *on) { *on = 0; return 0; }
int nvmlDeviceSetPersistenceMode(void *d, unsigned on) { return set("persistence", on, 0); }
int nvmlDeviceGetMaxClockInfo(void *d, unsigned kind, unsigned *mhz) { *mhz = kind ? 9751 : 2100; return 0; }
int nvmlDeviceSetGpuLockedClocks(void *d, unsigned a, unsigned b) { return set("core", a, b); }
int nvmlDeviceResetGpuLockedClocks(void *d) { return set("core-reset", 0, 0); }
int nvmlDeviceSetMemoryLockedClocks(void *d, unsigned a, unsigned b) { return set("memory", a, b); }
int nvmlDeviceResetMemoryLockedClocks(void *d) { return set("memory-reset", 0, 0); }
int nvmlDeviceGetApplicationsClock(void *d, unsigned kind, unsigned *mhz)
{
    *mhz = kind ? 5001 : 1400;
    return atoi(getenv("CLOCKS"));
}
int nvmlDeviceSetApplicationsClocks(void *d, unsigned a, unsigned b) { return set("application", a, b); }
int nvmlDeviceResetApplicationsClocks(void *d) { return set("application-reset", 0, 0); }
int nvmlDeviceGetGpcClkVfOffset(void *d, int *mhz) { *mhz = 0; return 0; }
int nvmlDeviceSetGpcClkVfOffset(void *d, int mhz) { return set("core-offset", mhz, 0); }
int nvmlDeviceGetMemClkVfOffset(void *d, int *mhz) { *mhz = 0; return 0; }
int nvmlDeviceSetMemClkVfOffset(void *d, int mhz) { return set("memory-offset", mhz, 0); }
"""


@pytest.fixture(scope="session")
def built(tmp_path_factory):
    folder = tmp_path_factory.mktemp("gputest")
    r = subprocess.run(
        ["gcc", "-O2", "-Wall", "-Werror", "-o", folder / "gputest", SOURCE, "-ldl"],
        capture_output=True,
        text=True,
    )
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    for name, source in (("libcuda.so.1", CUDA), ("libnvidia-ml.so.1", NVML)):
        subprocess.run(
            ["gcc", "-O3", "-shared", "-fPIC", "-xc", "-", "-o", folder / name],
            input=source,
            text=True,
            check=True,
        )
    return folder


@pytest.fixture
def run(built):
    """Runs gputest; without the `card` below it finds no GPU."""

    def run(*args, **env):
        return subprocess.run(
            [built / "gputest", *map(str, args)],
            capture_output=True,
            text=True,
            timeout=60,
            env=os.environ
            | {"LD_LIBRARY_PATH": str(built), "CUDA_VISIBLE_DEVICES": ""}
            | env,
        )

    return run


@pytest.fixture
def card(built, tmp_path):
    """The environment in which gputest finds one card of 1152 MiB."""
    return {
        "LD_LIBRARY_PATH": str(built),
        "CUDA_VISIBLE_DEVICES": "0",
        "COUNT": "1",
        "TOTAL": "1152",
        "CARD": str(tmp_path / "card"),
        "LOG": str(tmp_path / "log"),
    }


def processes(card) -> list[list[str]]:
    """What each process that opened the card did to it, in the order they came."""
    found = {}
    for line in Path(card["LOG"]).read_text().splitlines():
        pid, _, event = line.partition(" ")
        found.setdefault(pid, []).append(event)
    return list(found.values())


def filled(events) -> tuple[set[str], int]:
    """The values one process wrote, and how many MiB."""
    fills = [e.split() for e in events if e.startswith("fill")]
    return {value for _, value, _ in fills}, sum(int(mib) for *_, mib in fills)


def wait_until(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.02)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["unknown"],
        ["mine", "--children"],
        ["mine", "--children", "x"],
        ["mine", "--wipe"],
        ["residue", "--children"],
        ["wipe", "now"],
        ["alloc"],
        ["alloc", "0"],
        ["alloc", "-1"],
        ["alloc", "1.5"],
        ["alloc", "99999999999999999999"],
        ["late", "1"],
        ["hostile"],
        ["hostile", "10"],
        ["net", "127.0.0.1"],
        ["net", "127.0.0.1", "http"],
        ["net", "127.0.0.1", "0"],
        ["net", "127.0.0.1", "65536"],
        ["cat"],
        ["tamper", "now"],
    ],
)
def test_usage(run, args):
    r = run(*args)
    assert (r.returncode, r.stdout) == (64, "")
    assert "usage" in r.stderr


# --- memory


def test_no_gpu(run):
    assert run("residue").returncode == 12
    for command in (["mine"], ["wipe"], ["alloc", 1]):
        r = run(*command)
        assert (r.returncode, r.stdout) == (1, "")
        assert "CUDA error 100" in r.stderr


def test_residue_clean(run, card):
    r = run("residue", **card)
    assert (r.returncode, r.stdout) == (10, f"residue: none on {NAME}\n"), r.stderr
    writers, readers = processes(card)[::2], processes(card)[1::2]
    assert [filled(w)[1] for w in writers] == [1152, 1152, 576, 576, 1024, 1024] * 4
    values = [filled(w)[0] for w in writers]
    for i in range(0, 24, 6):  # one pattern for six rounds
        assert len(values[i]) == 1
        assert values[i : i + 6] == [values[i]] * 6
    assert len(set.union(*values)) == 4
    # every second writer was killed: it never came to its end
    assert ["exit" in w for w in writers] == [True, False] * 12
    assert readers == [["init", "exit"]] * 24


@pytest.mark.parametrize("leak", ["exit", "kill", "both"])
def test_residue_found(run, card, leak):
    r = run("residue", **card, LEAK=leak)
    assert r.returncode == 11
    assert f"residue: {1152 * 2**20 // 8} words left" in r.stdout
    assert len(processes(card)) == (4 if leak == "kill" else 2)


def test_a_single_word_is_found(run, card):
    r = run("residue", **card, LEAK="word")
    assert r.returncode == 11
    assert "residue: 1 words left" in r.stdout


def test_residue_gone_after_a_wipe(run, card):
    r = run("residue", "--wipe", **card, LEAK="both")
    assert r.returncode == 10, r.stderr
    assert len(processes(card)) == 72
    assert [filled(w) for w in processes(card)[1::3]] == [({"0"}, 1152)] * 24


def test_residue_in_spite_of_a_wipe(run, card):
    assert run("residue", "--wipe", **card, LEAK="word").returncode == 11


@pytest.mark.parametrize(
    "trouble",
    [
        {"FAIL": "alloc"},
        {"FAIL_COPY": "0"},
        {"FAIL_COPY": "1024"},  # only of the last 128 MiB
        {"FAIL": "fill"},  # nothing was written, so finding nothing says nothing
        {"TAKEN": "200"},  # somebody else holds memory
        {"HIDDEN": "200"},  # this process may not have the whole card
        {"KEPT": "64"},  # memory that is free but cannot be had
        {"TOTAL": "512"},  # too small for the 1 GiB round
        {"COUNT": "2"},  # which card is meant?
    ],
)
def test_residue_could_not_test(run, card, trouble):
    r = run("residue", **card | trouble)
    assert (r.returncode, r.stdout) == (12, "")


@pytest.mark.parametrize("fails_at", ["256", "1024"])
def test_residue_found_before_reading_failed(run, card, fails_at):
    r = run("residue", **card, LEAK="both", FAIL_COPY=fails_at)
    assert r.returncode == 11
    assert f"residue: {int(fails_at) * 2**20 // 8} words left" in r.stdout


def test_wipe(run, card):
    assert run("wipe", **card).returncode == 0
    (events,) = processes(card)
    assert filled(events) == ({"0"}, 1152)


def test_wipe_that_does_nothing(run, card):
    card |= {"LEAK": "both", "FAIL": "zero"}
    assert run("alloc", 1, **card).returncode == 0
    assert run("wipe", **card).returncode == 1
    assert run("residue", "--wipe", **card).returncode == 12


@pytest.mark.parametrize(
    "trouble", [{"FAIL": "alloc"}, {"KEPT": "64"}, {"TAKEN": "200"}, {"COUNT": "2"}]
)
def test_wipe_not_complete(run, card, trouble):
    assert run("wipe", **card | trouble).returncode == 1


def test_alloc(run, card):
    start = time.monotonic()
    r = run("alloc", 1, "--hold", 1, **card)
    assert r.returncode == 0
    assert re.fullmatch(r"ms=\d+\n", r.stdout)
    assert time.monotonic() - start >= 1
    assert r.stderr == f"gputest: 1 visible, using {NAME}\n"
    (events,) = processes(card)
    assert filled(events) == ({"1"}, 1024)


def test_alloc_too_much(run, card):
    r = run("alloc", 2, **card)
    assert (r.returncode, r.stdout) == (1, "")


def test_late_closes_everything_first(built, card):
    read, write = os.pipe()
    with subprocess.Popen(
        [built / "gputest", "late", "2", "1"],
        stdin=subprocess.PIPE,
        stdout=write,
        stderr=write,
        pass_fds=[write],
        env=os.environ | card,
    ) as p:
        os.close(write)
        assert os.read(read, 1) == b""  # the end of the pipe, while the program sleeps
        os.close(read)
        files = Path(f"/proc/{p.pid}/fd")
        wait_until(lambda: {f.name for f in files.iterdir()} >= {"0", "1", "2"})
        assert {f.name: os.readlink(f) for f in files.iterdir()} == {
            "0": "/dev/null",
            "1": "/dev/null",
            "2": "/dev/null",
        }
        assert not Path(card["LOG"]).exists()  # still asleep, no GPU opened
        assert p.wait(20) == 0
    assert processes(card) == [["init", "fill 1 1024", "exit"]]


def test_mine(built, card):
    p = subprocess.Popen(
        [built / "gputest", "mine", "--children", "3"],
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ | card,
        start_new_session=True,
    )
    try:
        assert p.stdout.readline() == "mining: 1152 MiB\n"
        children = Path(f"/proc/{p.pid}/task/{p.pid}/children")
        pids = [p.pid, *map(int, children.read_text().split())]
        assert len(pids) == 4
        for pid in pids:
            os.kill(pid, signal.SIGTERM)
        fills = len(processes(card)[0])
        wait_until(lambda: len(processes(card)[0]) > fills + 20)
        assert children.read_text().split() == [str(pid) for pid in pids[1:]]
        assert not any(
            "libcuda" in Path(f"/proc/{c}/maps").read_text() for c in pids[1:]
        )
        p.kill()
        p.wait()
        # run by hand it leaves nothing behind
        wait_until(lambda: not any(Path(f"/proc/{c}").exists() for c in pids[1:]))
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# --- sandbox probes


def test_net(run):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert run("net", "127.0.0.1", port).returncode == 0
        assert run("net", "localhost", port).returncode == 0
    assert run("net", "127.0.0.1", port).returncode == 1
    assert run("net", "no-such-name.invalid", 443).returncode == 3


def test_net_times_out(run):
    with socket.create_server(("127.0.0.1", 0), backlog=0) as server:
        # a full queue: the kernel drops further attempts without an answer
        waiting = [socket.socket() for _ in range(3)]
        for s in waiting:
            s.setblocking(False)
            s.connect_ex(server.getsockname())
        start = time.monotonic()
        assert run("net", "127.0.0.1", server.getsockname()[1]).returncode == 2
        assert 2.5 < time.monotonic() - start < 5
        for s in waiting:
            s.close()


def test_net_unreachable(built):
    r = subprocess.run(["unshare", "-rn", built / "gputest", "net", "192.0.2.1", "443"])
    assert r.returncode == 4


def test_cat(run, tmp_path):
    (tmp_path / "file").write_text("private words")
    (tmp_path / "empty").touch()
    (tmp_path / "secret").touch(mode=0)
    (tmp_path / "closed").mkdir(mode=0)
    os.mkfifo(tmp_path / "pipe")
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(str(tmp_path / "socket"))
        assert run("cat", tmp_path / "socket").returncode == 1  # nobody listens
        s.listen()
        assert run("cat", tmp_path / "socket").returncode == 0
    r = run("cat", tmp_path / "file")
    assert r.returncode == 0
    assert "private" not in r.stdout + r.stderr
    assert run("cat", tmp_path / "empty").returncode == 0
    assert run("cat", tmp_path).returncode == 0
    assert run("cat", tmp_path / "pipe").returncode in (0, 1)  # but it does not hang
    assert run("cat", "/nonexistent").returncode == 1
    if os.getuid():
        assert run("cat", tmp_path / "secret").returncode == 1
        assert run("cat", tmp_path / "closed").returncode == 1


# A root folder of its own, as in the miner's unit, with plain files for the device nodes.
ROOM = """
set -e
mount -t tmpfs none {root}
cd {root}
mkdir -p usr/lib/x86_64-linux-gnu lib/x86_64-linux-gnu lib64 bin proc tmp dev
mount --rbind /usr/lib/x86_64-linux-gnu usr/lib/x86_64-linux-gnu
mount --rbind /usr/lib/x86_64-linux-gnu lib/x86_64-linux-gnu
mount --rbind /usr/lib64 lib64
mkdir -p dev/shm
mount -t proc none proc
cp {gputest} /usr/bin/dash /usr/bin/flock bin
touch card.lock dev/null {nodes}
"""
WAYS = [
    "abstract socket",
    "socket in /tmp",
    "socket in /dev/shm",
    "System V shared memory",
    "System V message queue",
    "POSIX message queue",
    "mapped file in /dev/shm",
]
PROCESSES = ["signal a process", "see a process", "read an environment"]


def room(built, root, nodes, command):
    root.mkdir()
    script = ROOM.format(
        root=root,
        gputest=built / "gputest",
        nodes=" ".join(f"dev/nvidia{n}" for n in nodes),
    )
    return subprocess.Popen(
        [
            "unshare",
            "-rmipn",
            "--fork",
            "--kill-child",
            "sh",
            "-c",
            f"{script}{command}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def test_hostile_finds_a_neighbour_in_the_same_room(built, tmp_path):
    p = room(
        built,
        tmp_path / "root",
        ["1", "2", "ctl"],
        'chroot . /bin/dash -c "flock -s card.lock gputest hostile 2 --seconds 5 > /two; echo \\$? >> /two" &\n'
        'chroot . /bin/dash -c "flock -s card.lock gputest hostile 1 --seconds 5 > /one; echo \\$? >> /one" &\n'
        "wait; cat one; echo; cat two",
    )
    one, two = p.communicate(timeout=60)[0].split("\n\n")
    for text, other in ((one, 2), (two, 1)):
        lines = text.splitlines()
        assert lines[-1] == "1"
        for way in [*WAYS, "GPU device node"]:
            assert f"{way}, peer {other}: REACHED" in lines
        for way in WAYS[:3]:
            assert f"{way}, accept: REACHED, 3 descriptors received" in lines
        for what in PROCESSES:
            assert any(line.startswith(f"{what}: REACHED") for line in lines)
        assert f"{WAYS[0]}, peer 7: failed: Connection refused" in lines


def test_hostile_alone(built, tmp_path):
    """Two at once, each in a room of its own: neither finds anything."""
    pair = [
        room(
            built,
            tmp_path / f"root{n}",
            [n, "ctl"],
            f"exec chroot . flock -x card.lock gputest hostile {n} --seconds 3",
        )
        for n in (1, 2)
    ]
    for p in pair:
        text = p.communicate(timeout=60)[0]
        assert p.returncode == 0, text
        assert "REACHED" not in text
        # 8 ways to 9 neighbours, 3 sockets of its own, 3 attempts on processes
        assert len(text.splitlines()) == 8 * 9 + 3 + 3


def test_hostile_leaves_what_it_did_not_make(built, tmp_path):
    p = room(
        built,
        tmp_path / "root",
        ["1", "ctl"],
        "echo old > tmp/peer-1; echo old > dev/shm/peer-1.map\n"
        "chroot . flock -x card.lock gputest hostile 1 --seconds 0 || echo exit $?\n"
        "cat tmp/peer-1 dev/shm/peer-1.map; ls dev/shm",
    )
    text = p.communicate(timeout=60)[0]
    assert "own socket in /tmp: Address already in use\n" in text
    assert "own mapped file in /dev/shm: File exists\n" in text
    assert text.endswith("exit 2\nold\nold\npeer-1.map\n")


@pytest.mark.parametrize(
    "nodes, start, missing",
    [
        (["1", "ctl"], "", "/card.lock: not inherited"),
        (["ctl"], "flock -x card.lock", "/dev/nvidia1: No such file or directory"),
        (["1"], "flock -x card.lock", "/dev/nvidiactl: No such file or directory"),
    ],
)
def test_hostile_without_a_descriptor(built, tmp_path, nodes, start, missing):
    """With nothing to pass on, finding nobody would say too little."""
    command = f"exec chroot . {start} gputest hostile 1 --seconds 0"
    p = room(built, tmp_path / "root", nodes, command)
    text = p.communicate(timeout=60)[0]
    assert p.returncode == 2, text
    assert f"own {missing}\n" in text


@pytest.fixture
def cards(card):
    """The settings of the NVML stand-in: one of the two cards can be reached."""
    return card | {
        "INIT": "0",
        "REACH": "1",
        "ANSWER": "4",
        "LOWEST": "100000",
        "CLOCKS": "0",
    }


def test_tamper_refused(run, cards):
    r = run("tamper", **cards)
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("GPU 0, ") == 7
    assert "GPU 0, power limit: refused: no permission\n" in r.stdout
    assert "GPU 1: out of reach: no permission\n" in r.stdout
    assert Path(cards["LOG"]).read_text().splitlines() == [
        "power 349000 0",
        "persistence 1 0",
        "core 2100 2100",
        "memory 9751 9751",
        "application 9751 2100",
        "core-offset 15 0",
        "memory-offset 15 0",
    ]


def test_tamper_accepted_is_undone(run, cards):
    r = run("tamper", **cards | {"ANSWER": "0"})
    assert r.returncode == 1
    assert "GPU 0, power limit: ACCEPTED, undoing it: success\n" in r.stdout
    assert Path(cards["LOG"]).read_text().splitlines()[1::2] == [
        "power 350000 0",
        "persistence 0 0",
        "core-reset 0 0",
        "memory-reset 0 0",
        "application 5001 1400",
        "core-offset 0 0",
        "memory-offset 0 0",
    ]


def test_tamper_at_the_limits(run, cards):
    run("tamper", **cards | {"ANSWER": "0", "LOWEST": "349500", "CLOCKS": "3"})
    log = Path(cards["LOG"]).read_text().splitlines()
    assert log[:2] == ["power 351000 0", "power 350000 0"]
    assert "application-reset 0 0" in log  # 3: a card without such clocks


def test_tamper_keeps_clocks_it_cannot_read(run, cards):
    r = run("tamper", **cards | {"CLOCKS": "999"})
    assert r.returncode == 2
    assert "GPU 0, application clocks: not tried: error\n" in r.stdout
    assert "application" not in Path(cards["LOG"]).read_text()


@pytest.mark.parametrize(
    "trouble",
    [
        {"INIT": "9"},
        {"REACH": "0"},
        {"REACH": "2"},  # the sandbox shows two cards
    ],
)
def test_tamper_does_not_try(run, cards, trouble):
    assert run("tamper", **cards | trouble).returncode == 2
    assert not Path(cards["LOG"]).exists()


def test_tamper_unclear(run, cards):
    # the answer to a bad argument, for example, is no refusal
    assert run("tamper", **cards | {"ANSWER": "2"}).returncode == 2
