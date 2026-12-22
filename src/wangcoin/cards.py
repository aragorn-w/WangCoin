"""Which cards exist, and what the kernel and the files on disk say about their use.

Something that cannot be read never makes a card look free: such a registration
counts, such a claim is live, such a lock is held.
"""

import contextlib
import fcntl
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NAME = "(?:cgroup|sticky)-([0-9a-f]{8})-[0-9]+-[0-9a-f]{8}"  # of a registration
PAUSE = r"/(?:.*/)?wangcoin-pause-[a-z0-9-]+\.[0-9]+\.service"


@dataclass(frozen=True)
class Paths:
    state: Path = Path("/var/lib/wangcoin")
    run: Path = Path("/run/wangcoin")
    cgroup: Path = Path("/sys/fs/cgroup")
    gpus: Path = Path("/proc/driver/nvidia/gpus")
    locks: Path = Path("/proc/locks")
    dpkg: Path = Path("/var/lib/dpkg")
    boot_id: str = field(default_factory=lambda: BOOT_ID.read_text().strip())
    driver: Path = Path("/sys/module/nvidia/version")


def _gpus(p: Paths) -> list[tuple[str, str | None, int]]:
    """PCI address, UUID and minor of each GPU; no UUID while it shows as "GPU-???"."""
    found = []
    for file in p.gpus.glob("*/information"):
        text = file.read_text()
        uuid = re.search(rf"^GPU UUID:\s*(GPU-{UUID})\s*$", text, re.MULTILINE)
        minor = re.search(r"^Device Minor:\s*(\d+)\s*$", text, re.MULTILINE)
        if minor:
            slot = file.parent.name.rpartition(".")[0]
            found.append((slot, uuid and uuid[1], int(minor[1])))
    return found


def gpu_minors(p: Paths) -> dict[str, int]:
    """Full UUID -> minor."""
    return {uuid: minor for _, uuid, minor in _gpus(p) if uuid}


def gpu_slots(p: Paths) -> dict[str, int]:
    """PCI address as in Xid lines, "0000:01:00" -> minor."""
    return {slot: minor for slot, _, minor in _gpus(p)}


def driver_version(p: Paths) -> str:
    """The loaded NVIDIA module's version, or "" while none is loaded."""
    try:
        return p.driver.read_text().strip()
    except FileNotFoundError:
        return ""


def miner_unit(minor: int) -> str:
    return f"wangcoin-miner@{minor}.service"


def populated(p: Paths, cgroup: str) -> bool | None:
    """Whether a cgroup, "/system.slice/x.scope", has a process; None = cannot tell."""
    folder = p.cgroup / cgroup.lstrip("/")
    try:
        lines = (folder / "cgroup.events").read_bytes().splitlines()
    except FileNotFoundError:
        # Gone, but only a readable tree without the folder proves it.
        try:
            (p.cgroup / "cgroup.controllers").read_bytes()
        except OSError:
            return None
        return None if os.path.lexists(folder) else False
    except OSError:
        return None
    if b"populated 1" in lines:
        return True
    return False if b"populated 0" in lines else None


@dataclass(frozen=True)
class Hold:
    path: Path
    kind: str  # "cgroup", "sticky", or "unreadable" (also for a malformed one)
    boot: str  # of a malformed one: the start of the boot id in its name, or ""
    target: str
    label: str


def _read(path: Path, size: int = -1, follow: bool = False) -> bytes:
    """The start of a regular file. Anything else raises OSError and is not opened."""
    if not stat.S_ISREG(path.stat(follow_symlinks=follow).st_mode):
        raise OSError(f"{path} is not a regular file")
    with path.open("rb") as file:
        return file.read(size)


def _parse(path: Path, text: str) -> Hold | None:
    lines = text.removesuffix("\n").split("\n")
    if len(lines) != 4 or not all(lines) or "\0" in text:
        return None
    boot, kind, target, label = lines
    if kind == "cgroup":
        parts = target[1:].split("/")
        good = target.startswith("/") and not {"", ".", ".."} & set(parts)
    else:
        good = kind == "sticky"
    if not good or not re.fullmatch(UUID, boot):
        return None
    return Hold(path, kind, boot, target, label)


def holds(p: Paths, where: str) -> list[Hold]:
    """The registrations of a card ("0" to "9") or of "maintenance", counting or not.

    A folder that is missing or cannot be listed is returned as one unreadable Hold.
    """
    folder = p.state / "holds" / where
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return [Hold(folder, "unreadable", "", "", "")]
    found = []
    for path in (folder / name for name in names if not name.startswith(".")):
        boot = ""
        try:
            data = _read(path)
            # A power cut can leave an empty file; its name still has the boot id.
            if named := re.fullmatch(NAME, path.name):
                boot = named[1]
            hold = _parse(path, data.decode())
        except FileNotFoundError:
            continue  # its owner has removed it since the listing
        except (OSError, UnicodeDecodeError):
            hold = None
        found.append(hold or Hold(path, "unreadable", boot, "", ""))
    return found


def counts(p: Paths, h: Hold) -> bool:
    if h.kind == "unreadable":
        return p.boot_id.startswith(h.boot)
    if h.boot != p.boot_id:
        return False
    return h.kind != "cgroup" or populated(p, h.target) is not False


def clean(p: Paths, where: str) -> list[Hold]:
    """Removes the registrations that do not count and returns the rest."""
    rest = []
    for hold in holds(p, where):
        if counts(p, hold):
            rest.append(hold)
        else:
            hold.path.unlink(missing_ok=True)
    return rest


def _cgroup(p: Paths, pid: str) -> str:
    """The cgroup of a process, "" if nobody can tell."""
    with contextlib.suppress(OSError, UnicodeError):
        text = (p.locks.parent / pid / "cgroup").read_bytes().decode()
        if text.startswith("0::/") and text.endswith("\n"):
            return text[3:-1]
    return ""


def _within(cgroup: str, others: Iterable[str]) -> bool:
    return any(f"{cgroup}/".startswith(f"{other}/") for other in others)


def own_jobs(p: Paths, found: Iterable[Hold]) -> set[str]:
    """The cgroups in `found` that are registered for a GPU job of which this process is
    a part."""
    me = _cgroup(p, "self")
    jobs = {hold.target for hold in found if hold.kind == "cgroup"}
    return {job for job in jobs if _within(me, [job])}


def is_nobodys(h: Hold, own: set[str]) -> bool:
    """Whether it is no work of somebody else: a pause only keeps miners away, and `own`
    are the caller's own GPU jobs."""
    if h.kind != "cgroup":
        return False
    return h.target in own or bool(re.fullmatch(PAUSE, h.target))


def nobodys_lock(p: Paths, minor: int, own: set[str]) -> bool:
    """Whether a card's lock is held, and by nothing but pauses and `own`."""
    try:
        at = os.stat(p.state / "cards" / str(minor))
        # Read twice: the kernel gives the list in pieces, and one lock can be left out.
        text = p.locks.read_text() + p.locks.read_text()
    except OSError:
        return False
    place = f"{os.major(at.st_dev):02x}:{os.minor(at.st_dev):02x}:{at.st_ino}"
    holders = re.findall(rf"(\w+) +(-?\d+) {place} ", text)
    for kind, pid in holders:
        cgroup = _cgroup(p, pid)
        if kind != "READ" or not (_within(cgroup, own) or re.fullmatch(PAUSE, cgroup)):
            return False
    return bool(holders)


def lock_is_free(path: Path) -> bool:
    """Takes the lock file exclusively without waiting and lets it go at once."""
    try:
        with open(path, "rb") as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def dpkg_busy(p: Paths) -> bool:
    """Whether a package transaction runs: one of dpkg's two lock files is held."""
    try:
        text = p.locks.read_text()
        files = [os.stat(p.dpkg / name) for name in ("lock", "lock-frontend")]
    except OSError:
        return True
    held = {
        (int(major, 16), int(minor, 16), int(inode))
        for major, minor, inode in re.findall(r" ([0-9a-f]+):([0-9a-f]+):(\d+) ", text)
    }
    return any(
        (os.major(s.st_dev), os.minor(s.st_dev), s.st_ino) in held for s in files
    )


def live_claims(folder: Path, boot_id: str) -> list[str]:
    """The names of the live GPU claims, judged as the host's own gpu-unclaimed does."""
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        absent = folder.parent.is_dir() and not folder.is_symlink()
        return [] if absent else [str(folder)]
    except OSError:
        return [str(folder)]
    if not os.access(folder, os.X_OK):
        return [str(folder)]
    live = []
    for name in names:
        if name.startswith("."):
            continue
        try:
            start = _read(folder / name, 37, follow=True)  # a boot id and its line end
            first = start.split(b"\n")[0].decode("ascii", "replace")
        except OSError:
            first = ""
        if not re.fullmatch(UUID, first) or first == boot_id:
            live.append(name)
    return live
