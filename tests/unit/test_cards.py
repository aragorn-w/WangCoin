import fcntl
import os
from pathlib import Path

import pytest
from conftest import BOOT, EARLIER_BOOT, uuid

from wangcoin import cards

SCOPE = "/system.slice/x.scope"


def test_gpu_minors(host):
    assert cards.gpu_minors(host.paths) == {
        uuid("a"): 2,
        uuid("b"): 3,
        uuid("c"): 0,
        uuid("d"): 1,
    }


def test_gpu_slots(host):
    assert cards.gpu_slots(host.paths) == {
        "0000:0a:00": 2,
        "0000:1b:00": 3,
        "0000:2c:00": 0,
        "0000:3d:00": 1,
    }


def test_a_gpu_whose_uuid_the_driver_does_not_know_yet(host):
    host.gpu("0000:c1:00", "GPU-????????-????-????-????-????????????", 4)
    assert 4 not in cards.gpu_minors(host.paths).values()
    assert cards.gpu_slots(host.paths)["0000:c1:00"] == 4


def test_no_driver_loaded(host):
    p = host.changed(gpus=host.root / "none", driver=host.root / "none")
    assert (cards.gpu_minors(p), cards.gpu_slots(p), cards.driver_version(p)) == (
        {},
        {},
        "",
    )


def test_driver_version(host):
    assert cards.driver_version(host.paths) == "600.10"


def test_miner_unit():
    assert cards.miner_unit(2) == "wangcoin-miner@" + "2.service"


def test_populated(host):
    host.cgroup(SCOPE, True)
    assert cards.populated(host.paths, SCOPE) is True


def test_not_populated(host):
    host.cgroup(SCOPE, False)
    assert cards.populated(host.paths, SCOPE) is False


def test_missing_cgroup_is_empty(host):
    assert cards.populated(host.paths, SCOPE) is False


def test_missing_cgroup_without_a_readable_root_is_unknown(host):
    (host.paths.cgroup / "cgroup.controllers").unlink()
    assert cards.populated(host.paths, SCOPE) is None


def test_unreadable_events_file_is_unknown(host):
    (host.cgroup(SCOPE, False) / "cgroup.events").chmod(0)
    assert cards.populated(host.paths, SCOPE) is None


@pytest.mark.parametrize("text", ["", "frozen 0\n", "populated 2\n"])
def test_events_file_without_the_answer_is_unknown(host, text):
    (host.cgroup(SCOPE, False) / "cgroup.events").write_text(text)
    assert cards.populated(host.paths, SCOPE) is None


def only_hold_counts(host) -> bool:
    [hold] = cards.holds(host.paths, "0")
    return cards.counts(host.paths, hold)


def test_hold_is_read(host):
    file = host.hold(0)
    assert cards.holds(host.paths, "0") == [
        cards.Hold(file, "cgroup", BOOT, SCOPE, "x.scope")
    ]
    assert cards.holds(host.paths, "1") == cards.holds(host.paths, "maintenance") == []


def test_hold_of_an_earlier_boot_does_not_count(host):
    host.cgroup(SCOPE, True)
    host.hold(0, boot=EARLIER_BOOT)
    host.hold(1, "sticky", "wolf", boot=EARLIER_BOOT)
    assert not only_hold_counts(host)
    [sticky] = cards.holds(host.paths, "1")
    assert not cards.counts(host.paths, sticky)


def test_hold_counts_while_its_cgroup_has_a_process(host):
    host.hold(0)
    assert not only_hold_counts(host)  # gone
    host.cgroup(SCOPE, True)
    assert only_hold_counts(host)
    host.cgroup(SCOPE, False)
    assert not only_hold_counts(host)  # empty


def test_hold_counts_if_its_cgroup_cannot_be_read(host):
    host.hold(0)
    (host.cgroup(SCOPE, False) / "cgroup.events").chmod(0)
    assert only_hold_counts(host)


def test_sticky_hold_counts(host):
    host.hold(0, "sticky", "wolf")
    assert only_hold_counts(host)


@pytest.mark.parametrize(
    "text",
    [
        "",
        f"{BOOT}\ncgroup\n{SCOPE}\n",
        f"{BOOT}\ncgroup\n{SCOPE}\nx.scope\nmore\n",
        f"{BOOT}\nother\n{SCOPE}\nx.scope\n",
        f"{EARLIER_BOOT[:-1]}\ncgroup\n{SCOPE}\nx.scope\n",
        f"{BOOT}\ncgroup\n\nx.scope\n",
        f"{BOOT}\ncgroup\n/\nx.scope\n",
        f"{BOOT}\ncgroup\nx.scope\nx.scope\n",
        f"{BOOT}\ncgroup\n/system.slice/../x.scope\nx.scope\n",
        f"{BOOT}\ncgroup\n/x\0.scope\nx.scope\n",
        f"{BOOT}\nsticky\n\nwolf\n",
        f"{EARLIER_BOOT}\nsticky\nwolf\n\n",
        f"{EARLIER_BOOT}\nsticky\nwolf\n{'x' * 9000}\nmore\n",
        f"{BOOT}\ncgroup\n{SCOPE}\n\udcff\n",
    ],
)
def test_malformed_hold_counts(host, text):
    host.hold(0).write_text(text, errors="surrogateescape")
    assert only_hold_counts(host)


PAUSED = "/user.slice/app.slice/wangcoin-pause-my-own.17.service"


@pytest.mark.parametrize(
    "kind,target,pause",
    [
        ("cgroup", PAUSED, True),
        ("cgroup", "/wangcoin-pause-a.1.service", True),
        ("cgroup", f"{PAUSED}/x.scope", False),
        ("cgroup", "/system.slice/my-wangcoin-pause-a.1.service", False),
        ("sticky", "wangcoin-pause-a.service", False),
        ("cgroup", SCOPE, False),
    ],
)
def test_a_pause_is_nobodys_work(host, kind, target, pause):
    host.hold(0, kind, target)
    assert [cards.is_nobodys(hold, set()) for hold in cards.holds(host.paths, "0")] == [
        pause
    ]


@pytest.mark.parametrize(
    "held,paused",
    [
        ([], False),
        ([("READ", PAUSED)], True),
        ([("READ", PAUSED), ("READ", "/wangcoin-pause-b.2.service")], True),
        ([("READ", PAUSED), ("READ", SCOPE)], False),
        ([("WRITE", PAUSED)], False),
        ([("READ", f"{PAUSED} ")], False),
        ([("READ", f"{PAUSED}\r")], False),
        ([("READ", None)], False),  # its holder has gone, or another system has it
    ],
)
def test_nobodys_lock(host, held, paused):
    proc = host.root / "proc-of-the-test"
    proc.mkdir()
    at = (host.paths.state / "cards/2").stat()
    place = f"{os.major(at.st_dev):02x}:{os.minor(at.st_dev):02x}"
    lines = [f"1: FLOCK  ADVISORY  WRITE 9 {place}:{at.st_ino + 1} 0 EOF"]
    for pid, (kind, cgroup) in enumerate(held, 100):
        lines.append(f"2: FLOCK  ADVISORY  {kind}  {pid} {place}:{at.st_ino} 0 EOF")
        if cgroup:
            (proc / str(pid)).mkdir()
            (proc / f"{pid}/cgroup").write_bytes(f"0::{cgroup}\n".encode())
    (proc / "locks").write_text("\n".join(lines) + "\n")
    assert cards.nobodys_lock(host.changed(locks=proc / "locks"), 2, set()) is paused


OWN = "/user.slice/gpu-yield-81-ab12.scope"


@pytest.mark.parametrize(
    "cgroup, ours",
    [
        (OWN, True),
        (f"{OWN}/deeper", True),
        (f"{OWN}x", False),
        ("/user.slice/gpu-yield-82-cd34.scope", False),
        ("/user.slice", False),
    ],
)
def test_the_lock_of_the_job_that_asks(host, cgroup, ours):
    proc = host.root / "proc-of-the-test"
    (proc / "100").mkdir(parents=True)
    (proc / "100/cgroup").write_text(f"0::{cgroup}\n")
    at = (host.paths.state / "cards/2").stat()
    place = f"{os.major(at.st_dev):02x}:{os.minor(at.st_dev):02x}:{at.st_ino}"
    (proc / "locks").write_text(f"1: FLOCK  ADVISORY  READ 100 {place} 0 EOF\n")
    p = host.changed(locks=proc / "locks")
    assert cards.nobodys_lock(p, 2, {OWN}) is ours
    assert not cards.nobodys_lock(p, 2, set())


@pytest.mark.parametrize(
    "me, own",
    [
        (f"0::{OWN}\n", [OWN]),
        (f"0::{OWN}/some/child\n", [OWN]),
        ("0::/system.slice/my-queue.service\n", ["/system.slice/my-queue.service"]),
        ("0::/user.slice/session-3.scope\n", []),
        ("0::/\n", []),
        ("0::/\udcff.scope\n", []),
        (None, []),
    ],
)
def test_the_jobs_that_ask(host, me, own):
    """gpu-yield registers a scope of its own, or the unit that was made for the job."""
    proc = host.root / "proc-of-the-test"
    (proc / "self").mkdir(parents=True)
    if me:
        (proc / "self/cgroup").write_bytes(me.encode(errors="surrogateescape"))
    host.hold(0, target=OWN)
    host.hold(0, target="/system.slice/my-queue.service")
    host.hold(0, "sticky", "wolf")
    p = host.changed(locks=proc / "locks")
    found = cards.holds(p, "0")
    assert cards.own_jobs(p, found) == set(own)
    nobodys = [hold.target for hold in found if cards.is_nobodys(hold, set(own))]
    assert nobodys == own


def test_nobodys_lock_beside_a_process_with_an_odd_name(host):
    proc = host.root / "proc-of-the-test"
    (proc / "100").mkdir(parents=True)
    (proc / "100/cgroup").write_bytes(b"0::/\xff.service\n")
    at = (host.paths.state / "cards/2").stat()
    place = f"{os.major(at.st_dev):02x}:{os.minor(at.st_dev):02x}:{at.st_ino}"
    (proc / "locks").write_text(f"1: FLOCK  ADVISORY  READ 100 {place} 0 EOF\n")
    assert not cards.nobodys_lock(host.changed(locks=proc / "locks"), 2, set())


def test_nobodys_lock_when_nobody_can_tell(host):
    assert not cards.nobodys_lock(host.changed(locks=host.root / "none"), 2, set())
    (host.paths.state / "cards/2").unlink()
    assert not cards.nobodys_lock(host.paths, 2, set())


def test_nobodys_lock_with_a_real_lock(host):
    p = host.changed(locks=Path("/proc/locks"))
    assert not cards.nobodys_lock(p, 2, set())
    with host.locked(p.state / "cards/2", shared=True):  # by this test: no pause
        assert not cards.nobodys_lock(p, 2, set())


@pytest.mark.parametrize("data", [b"", b"\0" * 60, b"\xff\n"])
def test_malformed_hold_from_an_earlier_boot_goes(host, data):
    """What a power cut can leave behind; the name still tells the boot."""
    old = host.hold(0, boot=EARLIER_BOOT)
    old.write_bytes(data)
    now = host.hold(0)
    now.write_bytes(data)
    assert [hold.path for hold in cards.clean(host.paths, "0")] == [now]
    assert not old.exists()


def test_unreadable_hold_from_an_earlier_boot_counts(host):
    host.hold(0, boot=EARLIER_BOOT).chmod(0)
    assert only_hold_counts(host)


def test_unreadable_hold_counts(host):
    host.hold(0).chmod(0)
    assert only_hold_counts(host)


@pytest.mark.parametrize(
    "make", [Path.mkdir, os.mkfifo, lambda path: path.symlink_to("gone")]
)
def test_hold_that_is_no_file_counts(host, make):
    make(host.paths.state / "holds/0/cgroup")
    assert only_hold_counts(host)


def test_holds_folder_that_cannot_be_listed_counts(host):
    folder = host.paths.state / "holds/0"
    folder.chmod(0)
    try:
        assert only_hold_counts(host)
        assert [h.path for h in cards.clean(host.paths, "0")] == [folder]
    finally:
        folder.chmod(0o755)
    folder.rmdir()
    assert only_hold_counts(host)


def test_clean_removes_exactly_what_does_not_count(host):
    host.cgroup("/system.slice/live.scope", True)
    live, sticky = (
        host.hold(0, target="/system.slice/live.scope"),
        host.hold(0, "sticky", "wolf"),
    )
    broken = host.hold(0)
    broken.write_text("")
    host.hold(0)
    host.hold(0, "sticky", "wolf", boot=EARLIER_BOOT)
    unfinished = host.paths.state / "holds/0/.x"
    unfinished.write_text("")
    elsewhere = host.hold(1)
    assert {h.path for h in cards.clean(host.paths, "0")} == {live, sticky, broken}
    assert set(live.parent.iterdir()) == {live, sticky, broken, unfinished}
    assert elsewhere.exists()


def test_clean_removes_a_file_it_may_not_write(host):
    # Stands in for a file that belongs to root, which only root can make here.
    # Unlinking depends on the folder, not on the file's owner or mode.
    file = host.hold(0)
    file.chmod(0o444)
    assert cards.clean(host.paths, "0") == [] and not file.exists()


def test_lock_is_free(host):
    file = host.paths.state / "cards/0"
    file.chmod(0o444)  # belongs to root on a real host
    with host.locked(file, shared=True):
        assert not cards.lock_is_free(file)
    assert cards.lock_is_free(file)
    with file.open() as f:
        fcntl.flock(
            f, fcntl.LOCK_EX | fcntl.LOCK_NB
        )  # raises if lock_is_free had kept it


def test_lock_that_cannot_be_opened_is_not_free(host):
    assert not cards.lock_is_free(host.paths.state / "cards/9")


@pytest.mark.parametrize("name", ["lock", "lock-frontend"])
def test_dpkg_busy_from_the_real_list_of_locks(host, name):
    p = host.changed(locks=Path("/proc/locks"))
    assert not cards.dpkg_busy(p)
    with (p.dpkg / name).open("w") as f:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cards.dpkg_busy(p)
    assert not cards.dpkg_busy(p)


def test_dpkg_not_busy_while_other_files_are_locked(host):
    lock = (host.paths.dpkg / "lock").stat()
    device = f"{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}"
    host.paths.locks.write_text(
        f"1: POSIX  ADVISORY  WRITE 71 {device}:{lock.st_ino}0 0 EOF\n"
        f"2: FLOCK  ADVISORY  WRITE {lock.st_ino} ff:ff:{lock.st_ino} 0 EOF\n"
    )
    assert not cards.dpkg_busy(host.paths)


def test_dpkg_counts_as_busy_if_the_locks_cannot_be_read(host):
    assert cards.dpkg_busy(host.changed(locks=host.root / "none"))


def test_claims(host, tmp_path):
    folder = tmp_path / "claims"
    assert cards.live_claims(folder, BOOT) == []
    folder.mkdir()
    (folder / "stale").write_text(f"{EARLIER_BOOT}\nstop it\n")
    os.truncate(folder / "stale", 1 << 40)  # its first line is enough
    (folder / "link").symlink_to("stale")
    (folder / ".new").write_text("")
    assert cards.live_claims(folder, BOOT) == []
    (folder / "wolf").write_text(f"{BOOT}\nstop it\n")
    (folder / "empty").touch()
    (folder / "malformed").write_text(f"{EARLIER_BOOT} \n")
    (folder / "nul").write_text(f"{EARLIER_BOOT}\0\n")
    (folder / "unreadable").write_text(f"{EARLIER_BOOT}\n")
    (folder / "unreadable").chmod(0)
    (folder / "folder").mkdir()
    live = ["empty", "folder", "malformed", "nul", "unreadable", "wolf"]
    assert cards.live_claims(folder, BOOT) == live


def test_claim_that_is_no_regular_file_is_live(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    fd = os.open(tmp_path / "pipe", os.O_RDWR)
    os.write(fd, f"{EARLIER_BOOT}\n".encode())
    assert cards.live_claims(tmp_path, BOOT) == ["pipe"]
    os.close(fd)


@pytest.mark.parametrize("mode", [0, 0o400])  # unreadable; or its files are
def test_claims_folder_that_cannot_be_listed_is_one_live_claim(tmp_path, mode):
    folder = tmp_path / "claims"
    folder.mkdir()
    folder.chmod(mode)
    try:
        [claim] = cards.live_claims(folder, BOOT)
    finally:
        folder.chmod(0o755)
    assert str(folder) in claim


def test_claims_folder_that_may_exist_elsewhere_is_one_live_claim(tmp_path):
    link = tmp_path / "claims"
    link.symlink_to("gone")
    assert len(cards.live_claims(link, BOOT)) == 1
    assert len(cards.live_claims(tmp_path / "gone/claims", BOOT)) == 1


def test_the_defaults_are_the_real_paths():
    p = cards.Paths()
    assert (str(p.state), str(p.run)) == ("/var/lib/wangcoin", "/run/wangcoin")
    assert p.boot_id == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert cards.populated(p, "/init.scope") is True  # the real cgroup tree
