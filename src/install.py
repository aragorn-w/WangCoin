#!/usr/bin/python3 -I
"""Installs wangcoin on this host, switched off.

usage: sudo src/install.py install|update|uninstall|check [--local DIR]

install    everything; refuses while anything uses a GPU or could start to. Undoes it
           again if after that the host's gpu-job cannot run a job
update     replaces code, units, profiles and miners while mining is off, and adds
           cards that are new
uninstall  switches mining off and removes everything but the records. Without a usable
           host.json in DIR it takes the installed one
check      says how the host differs from the repository; changes nothing

DIR (default: local/ in the repository) holds host.json, payout/ and miners/.
Exit status: 0 done, 2 refused or undone; for `check`, 2 if something differs.

One of the keys in host.json:
supplies   the power supplies: [{"name": "left", "sensor": "/sys/.../power1_input",
           "watts": 1200, "cards": ["GPU-...", ...]}, ...]. `sensor` is a pattern that
           fits one file of a hwmon driver: the load in microwatts. Miners stop when
           that is over `watts`, and start as far as there is room. Every card is in one
           supply. With [] nobody watches the power
And three that may be left out:
quiet      from when to when alerts wait, ten hours at most: ["21:00", "07:00"]
zone       the time zone of `quiet` and of the times in alerts, such as "Europe/Paris";
           else that of the host
ready      a file below /run that the host writes once its own checks after a start have
           passed, with the boot id as its first line. Nothing is mined before

The folder /var/lib/wangcoin means "installed": without it no miner can start, and a GPU
job does not look for one. With it, a job needs everything in it. So it is complete at
any time: while wangcoin is not installed it is called /var/lib/wangcoin.kept. There
`install` fills it and `uninstall` empties it, except for the records. One rename is all
that a GPU job can see, and it happens while this program holds every lock that a GPU
job takes. After a run that was killed, `install` and `uninstall` both put things right;
the file `untried` tells them of an installation beside which no GPU job has run yet.
Only that one is also taken away without the locks: there is no miner beside it.
"""

import argparse
import contextlib
import dataclasses
import fcntl
import functools
import glob
import grp
import hashlib
import json
import lzma
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
import zlib
import zoneinfo
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True  # root must leave no files in the repository
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wangcoin import cards, payout  # noqa: E402

OPT = "opt/wangcoin"
UNITS = "etc/systemd/system"
DROP_IN = f"{UNITS}/wangcoin-miner@.service.d/endpoints.conf"
NAMESPACE = "wangcoin"  # of the miners' journal, as in their unit
JOURNAL = f"etc/systemd/journald@{NAMESPACE}.conf"
JOURNALD = f"systemd-journald@{NAMESPACE}.service"
JOURNALS = f"systemd-journald*@{NAMESPACE}.*"  # with its two sockets
RECORDS = ("money", "state")  # in /var/lib/wangcoin; removed only if they are empty
ENABLED = ("wangcoin-market.timer", "wangcoin.service")
MARKS = "state/profiles.json"  # which miner each profile ever installed here had
ADMISSION = "gpu-admission.lock"  # held by jobs on a card without a lock file
# As long as one of these has a process, something of ours still runs.
CGROUPS = (
    "/wangcoin.slice",  # all miners
    "/wangcoinfwd.slice",
    "/system.slice/wangcoin.service",
    "/system.slice/wangcoin-market.service",
)
NAME = "[a-z0-9-]+"
KILL_LIMIT = 5  # seconds that a killed command gets to end
STOP_LIMIT = 60  # seconds until everything of ours must have stopped
CARDS_LIMIT = 5  # seconds until every card's lock must have been free
JOB_LIMIT = 30  # seconds in which a GPU job must have run after an installation
UNDO_LIMIT = 45  # seconds to get the locks back if it did not; it can hold one itself


class Refused(Exception):
    pass


def run(*argv, limit: float = 60) -> subprocess.CompletedProcess:
    """What it has started ends with it, if it has to be ended."""
    argv = [str(word) for word in argv]
    pipe = subprocess.PIPE
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=pipe,
            stderr=pipe,
            text=True,
            errors="replace",
            process_group=0,
        )
        try:
            out, err = process.communicate(timeout=limit)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            # Not for ever: one that is stuck in the kernel stays there.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(KILL_LIMIT)
            process.stdout.close()
            process.stderr.close()
            raise
    except (OSError, subprocess.TimeoutExpired) as error:
        stuck = isinstance(error, subprocess.TimeoutExpired) and process.poll() is None
        more = f", and process {process.pid} cannot be ended" if stuck else ""
        raise Refused(f"{argv[0]}: {error}{more}") from None
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def must(*argv, limit: float = 60) -> str:
    done = run(*argv, limit=limit)
    if done.returncode:
        raise Refused(f"{argv[0]} ended with {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def said(error: BaseException) -> str:
    known = isinstance(error, Refused | OSError)
    return str(error) if known else type(error).__name__


def lock(file) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def chown(path: Path, user: str, group: str | None = None) -> None:
    """Without a group, the user's own."""
    entry = pwd.getpwnam(user)
    number = grp.getgrnam(group).gr_gid if group else entry.pw_gid
    os.chown(path, entry.pw_uid, number, follow_symlinks=False)


def belongs(path: Path, user: str, group: str | None = None) -> bool:
    info = path.stat()
    try:
        number = grp.getgrnam(group).gr_gid if group else info.st_gid
        return (info.st_uid, info.st_gid) == (pwd.getpwnam(user).pw_uid, number)
    except KeyError:  # there is no such user or group yet
        return False


def temporary(path: Path) -> Path:
    """What a file is called until it is complete."""
    return path.with_name(f".{path.name}.new")


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _load(path: Path) -> dict:
    """A record; {} if there is none or it cannot be understood."""
    with contextlib.suppress(FileNotFoundError, ValueError):
        found = json.loads(path.read_bytes())
        if isinstance(found, dict):
            return found
    return {}


def is_program(path: Path) -> bool:
    return path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o755


def match(pattern: str, text: str, what: str) -> re.Match:
    if found := re.fullmatch(pattern, text):
        return found
    raise Refused(f"{what} is not valid: {text!r}")


def plain(member: tarfile.TarInfo, into: str) -> tarfile.TarInfo:
    """Lets through files, folders and links that point downwards, all with a plain mode.
    tarfile's data filter checks the rest and drops the owner."""
    parts = member.name.split("/") + member.linkname.split("/")
    known = member.isreg() or member.isdir() or member.issym()
    if not known or member.name.startswith("/") or ".." in parts:
        raise Refused(f"its archive has an entry that is not allowed: {member.name}")
    executable = member.isdir() or member.mode & 0o111
    member = tarfile.data_filter(member, into)
    return member.replace(mode=0o755 if executable else 0o644, deep=False)


def unpack(archive: Path, sha256: str, into: Path) -> None:
    """Checks a copy of the archive and unpacks that copy into the new folder `into`."""
    copy = into.with_name(f"{into.name}.archive")
    try:
        shutil.copyfile(archive, copy)
    except OSError as error:
        raise Refused(f"cannot copy {archive.name}: {error.strerror}") from None
    with copy.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != sha256:
            raise Refused(f"{archive.name} is not the file that the profile means")
    into.mkdir()
    try:
        with tarfile.open(copy, errorlevel=2) as tar:  # 2: no error is passed over
            tar.extractall(into, filter=plain)
    except (tarfile.TarError, zlib.error, lzma.LZMAError, EOFError, OSError) as error:
        why = str(error).partition("\n")[0]
        raise Refused(f"cannot unpack {archive.name}: {why}") from None
    copy.unlink()


class Installer:
    """`root` is / except in tests. Without `real`: no systemd, no other users."""

    def __init__(self, repo: Path, local: Path, root: Path, real: bool = True):
        self.repo, self.local, self.root, self.real = repo, local, root, real
        try:
            self.host = (local / "host.json").read_text()
            host = json.loads(self.host)
            self.user, self.profiles = host["user"], host["profiles"]
            self.locks, self.gpu_yield = host["install_locks"], Path(host["gpu_yield"])
            self.gpu_job = self.gpu_yield.with_name("gpu-job")
            self.claims = Path(host["claims"])
            # What the controller needs is checked here, too.
            paths = [host["claims"], host["pause"], host["gpu_yield"], *self.locks]
            alert = host["alert"]
        except (LookupError, TypeError, ValueError) as error:
            raise Refused(f"host.json: {type(error).__name__}: {error}") from None
        if not self.locks:
            raise Refused("host.json: install_locks is empty")
        if not isinstance(alert, list) or not all(isinstance(x, str) for x in alert):
            raise Refused("host.json: alert is not a list of texts")
        for path in (*paths, *(alert[:1] or [None])):
            if not isinstance(path, str) or not path.startswith("/"):
                raise Refused(f"host.json: not a full path: {path!r}")
        self.paths = cards.Paths(
            state=root / "var/lib/wangcoin",
            run=root / "run/wangcoin",
            cgroup=root / "sys/fs/cgroup",
            gpus=root / "proc/driver/nvidia/gpus",
            locks=root / "proc/locks",
            dpkg=root / "var/lib/dpkg",
            driver=root / "sys/module/nvidia/version",
        )
        self.state = self.paths.state
        self.kept = root / "var/lib/wangcoin.kept"  # its name while not installed
        self.kept_paths = dataclasses.replace(self.paths, state=self.kept)
        self.cards, self.enabled = self.state / "cards", self.state / "enabled"
        # Both keep wangcoin-start from switching mining on.
        self.untried = self.state / "untried"  # until a GPU job has run beside it
        self.updating = self.state / "updating"  # what is installed may be a mixture
        self.opt, self.staging = root / OPT, root / f"{OPT}.staging"
        self.etc = root / "etc/wangcoin"
        # Filled by plan(): path below the root -> content and mode; folder in miners/
        # -> archive, sha256 and profile; profile -> its program; name -> host and port;
        # coin -> its pool.
        self.files: dict[str, tuple[bytes, int]] = {}
        self.miners: dict[str, tuple[str, str, str]] = {}
        self.programs: dict[str, PurePosixPath] = {}
        self.endpoints: dict[str, tuple[str, int]] = {}
        self.pools: dict[str, str | None] = {}

    def usable(self) -> bool:
        """Whether the files are there that host.json names and `uninstall` needs. The
        admission lock may be missing where it can be made, and the folder of the
        claims where none was ever made."""

        def missing(path: Path) -> bool:
            return not os.path.lexists(path) and path.parent.is_dir()

        return (self.claims.is_dir() or missing(self.claims)) and all(
            os.path.isfile(file)
            or Path(file).name == ADMISSION
            and missing(Path(file))
            and os.access(Path(file).parent, os.W_OK)
            for file in (self.gpu_job, *self.locks)
        )

    # --- what belongs on the host

    def plan(self) -> None:
        """Works out and checks everything to install. Changes nothing."""
        src = self.repo / "src"
        for file in [*(src / "bin").iterdir(), *(src / "wangcoin").glob("*.py")]:
            if file.is_file() and not file.name.startswith("."):
                folder = "bin" if file.parent.name == "bin" else "lib/wangcoin"
                mode = 0o755 if file.stat().st_mode & 0o111 else 0o644
                self.files[f"{OPT}/{folder}/{file.name}"] = file.read_bytes(), mode
        # gputest is built from this copy, which shows `check` whether it is current.
        self._text(f"{OPT}/lib/gputest.c", (src / "gpu/gputest.c").read_text())
        self._check_host()
        self._text("etc/wangcoin/host.json", self.host)
        self._text(JOURNAL, (self.repo / "units/journald.conf").read_text())
        for name in self.profiles:
            try:
                self._profile(name)
            except Refused as error:
                raise Refused(f"profile {name}: {error}") from None
            except (OSError, LookupError, TypeError, ValueError, AttributeError) as e:
                raise Refused(f"profile {name}: {type(e).__name__}: {e}") from None
        self._units()

    def _check_host(self) -> None:
        """The keys that only the controller reads. `uninstall` does without them."""
        host = json.loads(self.host)
        if "supplies" not in host:
            raise Refused("host.json: supplies is missing; with [] nobody watches them")
        checks = {"supplies": self._supplies, "quiet": self._quiet}
        checks |= {"zone": zoneinfo.ZoneInfo, "ready": self._ready}
        for key in checks.keys() & host.keys():
            try:
                checks[key](host[key])
            except (Refused, TypeError, AttributeError, ValueError, KeyError) as error:
                raise Refused(f"host.json: {key}: {error}") from None

    def _supplies(self, supplies: list[dict]) -> None:
        if not isinstance(supplies, list):
            raise Refused("this is not a list")
        sensors = set()
        for supply in supplies:
            if supply.keys() != {"name", "sensor", "watts", "cards"}:
                raise Refused("each one has name, sensor, watts and cards")
            match("[A-Za-z0-9][A-Za-z0-9 ._-]*", supply["name"], "a name")
            sensor, watts = supply["sensor"], supply["watts"]
            match("/.*/power[0-9]+_(input|average)", sensor, "a sensor")
            files = glob.glob(sensor)
            if len(files) != 1 or not os.path.isfile(files[0]):
                raise Refused(f"{len(files)} files fit the sensor {sensor!r}, not one")
            sensors.add(os.path.realpath(files[0]))
            if type(watts) is not int or not 100 <= watts <= 3000:
                raise Refused(f"{watts!r} is no sensible number of watts")
            if not isinstance(supply["cards"], list):
                raise Refused("cards is not a list")
            for card in supply["cards"]:
                match(f"GPU-{cards.UUID}", card, "a card")
        names = {supply["name"] for supply in supplies}
        if min(len(names), len(sensors)) < len(supplies):
            raise Refused("two of them have the same name or sensor")
        if not supplies:
            return
        listed = cards.gpu_minors(self.paths)
        if len(listed) < len(self.minors):
            raise Refused("the driver does not know every card's UUID: run nvidia-smi")
        named = [card for supply in supplies for card in supply["cards"]]
        for card in sorted({*listed, *named}):
            if card not in listed:
                raise Refused(f"the driver does not list {card}")
            if (count := named.count(card)) != 1:
                raise Refused(f"{card} is in {count} of them, not in one")

    @staticmethod
    def _quiet(hours: list[str]) -> None:
        clock = "(?:[01][0-9]|2[0-3]):[0-5][0-9]"
        good = isinstance(hours, list) and len(hours) == 2 and hours[0] != hours[1]
        if not good or not all(re.fullmatch(clock, hour) for hour in hours):
            raise Refused(f'{hours!r} is not like ["21:00", "07:00"]')
        begin, end = (int(hour[:2]) * 60 + int(hour[3:]) for hour in hours)
        if (end - begin) % (24 * 60) > 10 * 60:
            raise Refused(
                "at most ten hours: the market job drops an alert after twelve"
            )

    @staticmethod
    def _ready(file: str) -> None:
        # In memory, so reading it cannot hang the controller; and gone after a restart.
        name = r"[\w-][\w.-]*"
        if not isinstance(file, str) or not re.fullmatch(f"/run(/{name})+", file):
            raise Refused(f"{file!r} is not a file below /run")

    def _text(self, path: str, text: str, mode: int = 0o644) -> None:
        self.files[path] = text.encode(), mode

    def _profile(self, name: str) -> None:
        match(NAME, name, "its name")
        text = (self.repo / f"profiles/{name}.json").read_text()
        profile = json.loads(text)
        if profile["name"] != name:
            raise Refused("its file has another name")
        for endpoint, target in profile["endpoints"].items():
            match(NAME, endpoint, "an endpoint's name")
            found = match("([a-z0-9.-]+):([0-9]{1,5})", target, "an endpoint")
            address = found[1], int(found[2])
            if not 0 < address[1] < 65536:
                raise Refused(f"no such port: {address[1]}")
            if self.endpoints.setdefault(endpoint, address) != address:
                raise Refused(f"endpoint {endpoint} is another one in another profile")

        base = f"/{OPT}/bin/gputest"
        if miner := profile["miner"]:
            folder = match("[a-z0-9][a-z0-9.-]*", miner["dir"], "its miner's dir")[0]
            pattern = "[A-Za-z0-9][A-Za-z0-9._+-]*"
            archive = match(pattern, miner["archive"], "its archive's name")[0]
            sha256 = match("[0-9a-f]{64}", miner["sha256"], "its sha256")[0]
            known = self.miners.setdefault(folder, (archive, sha256, name))
            if known[:2] != (archive, sha256):
                raise Refused(f"another profile has another archive for {folder}")
            self._text(f"{OPT}/miners/{folder}.sha256", f"{sha256}\n")
            base = f"/{OPT}/miners/{folder}"

        address = ""
        if coin := profile["coin"]:
            match(NAME, coin, "its coin")
            # What the market job knows of a coin, it knows of one pool.
            pool = profile.get("pool")
            if pool == "":  # names no pool, as no key or null does
                pool = None
            if (other := self.pools.setdefault(coin, pool)) != pool:
                this = "it names no pool" if pool is None else f"its pool is {pool}"
                that = f"mines {coin} at {other}"
                if other is None:
                    that = f"of {coin} names no pool"
                raise Refused(
                    f"{this}, and another profile {that}: all profiles of a coin must "
                    "name one pool"
                )
            path = f"etc/wangcoin/payout/{coin}.json"
            if path not in self.files:
                record = (self.local / f"payout/{coin}.json").read_text()
                self._text(path, record, 0o640)
            address = json.loads(self.files[path][0])["address"]
            if not payout.valid_address(address, profile["address_prefix"]):
                raise Refused("its payout address has a wrong prefix or checksum")

        argv = (miner or profile)["argv"]
        self.programs[name] = program = PurePosixPath(argv[0])
        odd = ".." in argv[0] or "@" in argv[0] or str(program) != argv[0]
        if odd or not program.is_relative_to(base):
            raise Refused(f"its program is not in {base}, or named oddly")
        argv = [word.replace("@ADDRESS@", address) for word in argv]
        if any("\n" in word or "\0" in word for word in argv):
            raise Refused("an argument has a line break")
        self._text(f"{OPT}/profiles/{name}/profile.json", text)
        self._text(f"{OPT}/profiles/{name}/argv", "".join(f"{x}\n" for x in argv))

    def _units(self) -> None:
        for file in (self.repo / "units").iterdir():
            if file.suffix in (".service", ".slice", ".timer"):
                self._unit(file.name, file.read_text())
        numbers: dict[str, int] = {}  # a pool's host name -> the N of its 127.1.0.N
        listens: dict[str, str] = {}
        for name, (host, port) in sorted(self.endpoints.items()):
            listen = f"127.1.0.{numbers.setdefault(host, len(numbers) + 1)}:{port}"
            if listen in listens:
                raise Refused(f"endpoints {listens[listen]} and {name} are the same")
            listens[listen] = name
            self._text(f"{OPT}/endpoints/{name}", f"{host} {port}\n")
            for kind in ("service", "socket"):
                text = (self.repo / f"units/fwd.{kind}.in").read_text()
                text = text.replace("@ENDPOINT@", name).replace("@LISTEN@", listen)
                self._unit(f"wangcoin-fwd-{name}@.{kind}", text)
        hosts = "".join(f"127.1.0.{n} {host}\n" for host, n in numbers.items())
        self._text(f"{OPT}/etc/hosts", f"127.0.0.1 localhost\n{hosts}")
        if self.endpoints:
            names = sorted(self.endpoints)
            sockets = " ".join(f"wangcoin-fwd-{name}@%i.socket" for name in names)
            text = f"[Unit]\nRequires={sockets}\nAfter={sockets}\n"
            self._text(DROP_IN, f"# Every endpoint of every profile.\n{text}")

    def _unit(self, name: str, text: str) -> None:
        # Any other could replace one of the host's, and `uninstall` would not find it.
        match(
            r"wangcoin[a-z0-9@-]*\.(service|socket|slice|timer)", name, "a unit's name"
        )
        text = text.replace("@USER@", self.user)
        if left := re.search("@[A-Z]+@", text):
            raise Refused(f"unit {name}: {left[0]} has no value")
        for program in re.findall(rf"^ExecStart=.*?/({OPT}/\S+)", text, re.MULTILINE):
            if self.files.get(program, (b"", 0))[1] != 0o755:
                raise Refused(f"/{program} is missing or no program; {name} starts it")
        self._text(f"{UNITS}/{name}", text)

    @functools.cached_property
    def minors(self) -> set[int]:
        """The cards that the driver lists. Read once: each needs all of its files."""
        if found := set(cards.gpu_slots(self.paths).values()):
            return found
        raise Refused("the NVIDIA driver lists no GPU")

    def installed(self) -> set[int]:
        """The cards that have a lock file."""
        with contextlib.suppress(FileNotFoundError):
            return {int(name) for name in os.listdir(self.cards) if name.isdigit()}
        return set()

    def folders(self, state: Path) -> dict[Path, str]:
        """Folder -> owner, parents first. Everybody may read them."""
        user, etc = self.user, self.etc
        places = [*sorted(self.minors), "maintenance"]
        code = {folder for path in self.files for folder in PurePosixPath(path).parents}
        code = {self.root / folder for folder in code if folder.is_relative_to(OPT)}
        return {
            **dict.fromkeys((state, state / "holds"), "root"),
            **{state / f"holds/{place}": user for place in places},
            state / "state": user,
            state / "state/residue": user,
            state / "state/gpu-error": user,
            state / "money": "wangcoin-money",
            **dict.fromkeys((etc, etc / "payout"), "root"),
            **dict.fromkeys(sorted({*code, self.opt / "miners"}), "root"),
        }

    def commands(self) -> dict[Path, str]:
        """Links that put our commands on everybody's PATH: link -> target."""
        return {
            self.root / f"usr/local/bin/{PurePosixPath(path).name}": f"/{path}"
            for path in self.files
            if path.startswith(f"{OPT}/bin/wangcoin-")
        }

    def our_units(self) -> list[Path]:
        units = self.root / UNITS
        return [*units.glob("wangcoin*"), *units.glob(".wangcoin*.new")]

    def our_journal(self) -> list[Path]:
        """What the miners' journal needs and leaves behind."""
        found = [self.root / JOURNAL, temporary(self.root / JOURNAL)]
        for folder in ("var/log/journal", "run/log/journal"):
            found += (self.root / folder).glob(f"*.{NAMESPACE}")
        return [*found, self.root / f"run/systemd/journal.{NAMESPACE}"]

    def our_links(self) -> list[Path]:
        links = (self.root / "usr/local/bin").glob("wangcoin-*")
        links = [path for path in links if path.is_symlink()]
        return [path for path in links if os.readlink(path).startswith(f"/{OPT}/")]

    def strays(self) -> list[Path]:
        """What an earlier version installed and this one does not have."""
        wanted = {self.opt / "bin/gputest", *self.commands()}
        wanted |= {self.root / path for path in self.files}
        wanted |= {self.opt / f"miners/{folder}" for folder in self.miners}
        # Not folders for drop-ins, nor links to one: they are the maintainer's.
        found = [x for x in self.our_units() if not x.is_dir() and x.suffix != ".d"]
        found += [self.root / DROP_IN, *self.our_links()]
        found.append(temporary(self.root / JOURNAL))
        for folder in ((self.root / DROP_IN).parent, self.etc):
            found += folder.rglob(".*.new")  # of a run that was killed
        for folder in self.opt.glob("*"):
            # What a link leads to is not ours, and no file of ours is right here.
            if folder.is_symlink() or not folder.is_dir():
                found.append(folder)
                continue
            deep = folder.name != "miners"
            files = folder.rglob("*") if deep else folder.glob("*")
            found += [x for x in files if not deep or x.is_symlink() or not x.is_dir()]
        return [path for path in found if path not in wanted and os.path.lexists(path)]

    def ours(self) -> list[Path]:
        """Everything that `uninstall` removes once /var/lib/wangcoin has its other name.
        Without that folder and with nothing here, nothing is installed."""
        found = [self.opt, self.staging, self.root / "run/wangcoin-fwd"]
        found += [*self.our_units(), *self.our_links(), *self.our_journal()]
        found += [*self.not_kept(), self.etc]  # last, since `uninstall` may read it
        return [path for path in found if os.path.lexists(path)]

    def not_kept(self) -> list[Path]:
        return [path for path in self.kept.glob("*") if path.name not in RECORDS]

    # --- when not to go on

    @contextlib.contextmanager
    def only_one(self):
        folder = os.open(self.opt.parent, os.O_RDONLY | os.O_DIRECTORY)
        umask = os.umask(0o022)  # sudo may pass on a stricter one
        try:
            if not lock(folder):
                raise Refused("another install.py is running")
            for path in (self.state, self.kept):
                if path.is_symlink():  # what else is there might not be ours
                    raise Refused(f"{path} is a link")
            yield
        finally:
            os.umask(umask)
            os.close(folder)

    @contextlib.contextmanager
    def locked(self, files, limit: float = 0):
        """Holds all these lock files exclusively until the end."""
        end = time.monotonic() + limit
        with contextlib.ExitStack() as held:
            for name in files:
                try:
                    if Path(name).name == ADMISSION:
                        self.make_lock_file(name)
                    file = held.enter_context(open(name, "rb"))
                    while not lock(file):
                        if time.monotonic() >= end:
                            raise Refused(f"{name} is held: a GPU is or may be used")
                        time.sleep(0.1)
                except OSError as error:
                    raise Refused(f"cannot lock {name}: {error.strerror}") from None
            yield

    def make_lock_file(self, name: str) -> None:
        """If it is missing: gpu-yield makes it only when it first needs it. The others
        have to be there, or a wrong name in host.json would lock nothing."""
        with contextlib.suppress(FileExistsError):  # a link counts, wherever it leads
            os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
            os.chmod(name, 0o644)
            if self.real:
                chown(Path(name), self.user)

    def everybody(self) -> list[Path | str]:
        """The lock files without which no GPU job can start, and the sampler's, which
        somebody can run by hand."""
        samplers = [state / "sampler" for state in (self.state, self.kept)]
        return [*self.locks, *filter(Path.exists, samplers)]

    @contextlib.contextmanager
    def alone(self):
        """Inside, nobody uses a GPU and no GPU job can start."""
        with self.locked(self.everybody()):
            self.refuse_use()
            self.refuse_packages()
            self.refuse_reserved(self.paths)
            if claims := cards.live_claims(self.claims, self.paths.boot_id):
                raise Refused(f"a GPU claim in {self.claims}: {', '.join(claims)}")
            yield

    def refuse_use(self) -> None:
        """Whoever uses a GPU without a lock, or with one that is not in our list."""
        nodes = sorted((self.root / "dev").glob("nvidia*"))
        if not nodes:
            raise Refused("there are no /dev/nvidia* files")
        # 0 and pids: used. 1 and not a word: unused. Anything else: it could not tell.
        done = run("/usr/bin/fuser", *nodes)
        if done.returncode == 0 and done.stdout.strip():
            raise Refused(f"a GPU is in use by process {done.stdout.strip()}")
        if done.returncode != 1 or done.stdout.strip() or done.stderr.strip():
            why = done.stderr.strip() or f"status {done.returncode}"
            raise Refused(f"cannot tell who uses the GPUs: fuser: {why}")
        # The gpu-job before gpu-yield left a flock around each job, and a job could
        # name a lock file of its own.
        changed = self.gpu_job.stat().st_ctime
        boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        for process in (self.root / "proc").glob("[0-9]*"):
            try:
                if (process / "comm").read_bytes() != b"flock\n":
                    continue
                fields = (process / "stat").read_text().rpartition(")")[2].split()
            except (FileNotFoundError, ProcessLookupError):
                continue  # it has ended
            if boot + int(fields[19]) / os.sysconf("SC_CLK_TCK") <= changed + 1:
                raise Refused(
                    f"process {process.name}, a flock, is older than the present"
                    " gpu-job: maybe a GPU job that holds none of our locks"
                )

    def refuse_packages(self) -> None:
        if cards.dpkg_busy(self.paths):
            raise Refused("a package transaction is running")

    def refuse_reserved(self, paths: cards.Paths) -> None:
        """Work whose launcher was killed shows up only here until it opens a GPU."""
        with contextlib.suppress(FileNotFoundError):
            for place in sorted(os.listdir(paths.state / "holds")):
                for hold in cards.holds(paths, place):
                    sticky = hold.kind == "sticky" and paths is self.kept_paths
                    # In a folder of that name Wolf could not release its own. It has no
                    # claim any more, or alone() would have refused.
                    if sticky and hold.target == "wolf":
                        continue
                    if cards.counts(paths, hold):
                        what = f"card {place} is" if place.isdigit() else f"{place}:"
                        by = hold.label or f"an unreadable entry, {hold.path.name}"
                        how = "wangcoin-status"
                        if sticky:
                            how = f"once that job has ended, delete {hold.path}"
                        raise Refused(f"{what} still reserved by {by} ({how})")

    def refuse_unless_off(self, paths: cards.Paths) -> None:
        if os.path.lexists(paths.state / "enabled"):
            raise Refused("mining is switched on: wangcoin-stop first")
        if running := self.running():
            raise Refused(f"still running, or cannot be told: {running}")

    def refuse_another_user(self) -> None:
        """The one of before could not register a GPU job any more."""
        was = _load(self.etc / "host.json").get("user")
        same = was == self.user
        if was is None:  # it cannot be read
            holds = self.state / "holds"
            was = f"the owner of {holds}/*"
            ours = [belongs(folder, self.user) for folder in holds.glob("*")]
            same = not self.real or (any(ours) and all(ours))
        if not same:
            raise Refused(
                f"host.json: the user is {self.user}, but {was} is installed: for "
                "another one, uninstall and install"
            )

    def running(self) -> str:
        """Only the cgroups count; systemd can call a unit stopped that is not."""
        there = [x for x in CGROUPS if cards.populated(self.paths, x) is not False]
        return ", ".join(there)

    # --- the four actions

    def install(self) -> None:
        with self.only_one():
            if os.path.lexists(self.state) and not self.untried.exists():
                raise Refused("already installed: use update")
            placing = False
            try:
                with self.prepared(self.kept), self.alone():
                    self.take_away()  # what a run that was killed has left
                    placing = True
                    try:
                        self.fill()
                        (self.kept / "untried").touch(0o644)
                        self.kept.rename(self.state)
                    except BaseException as error:
                        raise self.undo(error, contextlib.nullcontext()) from None
                self.try_a_job()
                self.sync()
                self.untried.unlink()
            except BaseException as error:
                if not placing or not os.path.lexists(self.state):
                    raise
                locks = self.locked(self.everybody(), UNDO_LIMIT)
                raise self.undo(error, locks) from None

    def update(self) -> None:
        with self.only_one():
            if not self.cards.is_dir():
                raise Refused("not installed")
            if self.untried.exists():
                raise Refused("the installation is unfinished: run install again")
            self.refuse_another_user()
            self.refuse_unless_off(self.paths)
            with self.prepared(self.state):
                new = self.minors - self.installed()
                with self.alone() if new else contextlib.nullcontext():
                    # Again, since building may have taken a while.
                    self.refuse_unless_off(self.paths)
                    self.refuse_packages()
                    self.updating.touch(0o644)
                    self.sync()
                    self.place(self.state)
                    for minor in new:  # it has its folder in holds/ by now
                        (self.cards / str(minor)).touch(0o644)
                self.sync()
                self.updating.unlink()

    def uninstall(self) -> None:
        with self.only_one():
            if not self.ours() and not os.path.lexists(self.state):
                self.remove_empty_kept()
                raise Refused("not installed")
            try:
                self.refuse_packages()
                self.enabled.unlink(missing_ok=True)
                self.stop_everything()
                with self.alone():
                    self.take_away()
                    self.remove_everything()
            except (Refused, OSError) as error:
                if os.path.lexists(self.enabled) or not self.state.exists():
                    raise
                left = ", but wangcoin is still installed"
                if self.untried.exists():  # and maybe no GPU job runs beside it
                    left = f". {self.step_aside()}"
                raise Refused(f"{error}. Mining is switched off{left}") from None

    def check(self) -> list[str]:
        """What is missing or different; [] if nothing is."""
        self.plan()
        if not os.path.lexists(self.state):
            half = "half removed: run install or uninstall"
            return [half if self.ours() else "not installed"]
        if self.opt.is_symlink():  # what it leads to is not ours
            return [f"/{OPT} is a link"]
        folder, file, link = stat.S_IFDIR | 0o755, stat.S_IFREG, stat.S_IFLNK | 0o777
        miners = [self.opt / f"miners/{name}" for name in self.miners]
        folders = [*self.folders(self.state), *miners, self.cards]
        wanted = [(path, folder, None) for path in folders]
        wanted += [
            (self.root / path, file | mode, data)
            for path, (data, mode) in self.files.items()
        ]
        wanted += [(path, link, target) for path, target in self.commands().items()]
        locks = [self.state / "sampler", *(self.cards / str(n) for n in self.minors)]
        wanted += [(path, file | 0o644, None) for path in locks]
        programs = {f"/{OPT}/bin/gputest", *map(str, self.programs.values())}
        programs = [self.root / name[1:] for name in sorted(programs)]
        found = [("no program", path) for path in programs if not is_program(path)]
        for path, mode, content in wanted:
            try:
                same = path.lstat().st_mode == mode
                if same and content is not None:
                    read = os.readlink if mode == link else Path.read_bytes
                    same = read(path) == content
            except (FileNotFoundError, NotADirectoryError):
                found.append(("missing", path))
            else:
                if not same:
                    found.append(("differs", path))
        if self.real:
            whose = [(path, x, None) for path, x in self.folders(self.state).items()]
            whose += [(path, "root", None) for path in (self.cards, *miners)]
            whose += [
                (self.root / path, "root", "wangcoin-money")
                for path, (_, mode) in self.files.items()
                if mode == 0o640
            ]
            for path, owner, group in whose:
                with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                    if not belongs(path, owner, group):
                        found.append((f"not {group or owner}'s", path))
        found += [("not in the repository", path) for path in self.strays()]
        if os.path.lexists(self.staging):
            found.append(("left by a run that was killed", self.staging))
        if self.untried.exists():
            found.append(("unfinished, run install again", self.untried))
        if self.updating.exists():
            found.append(("unfinished, run update again", self.updating))
        return [f"{what}: /{path.relative_to(self.root)}" for what, path in found]

    # --- their parts

    @contextlib.contextmanager
    def prepared(self, state: Path):
        """Everything slow, before any lock is taken: the test program is built and the
        miners are unpacked in a folder that is gone afterwards, whatever happens."""
        if not os.access(self.gpu_yield, os.X_OK):
            raise Refused(f"{self.gpu_yield} is not installed")
        if "gpu-yield" not in self.gpu_job.read_text():
            raise Refused(f"{self.gpu_job} does not use gpu-yield")
        if self.user not in (entry.pw_name for entry in pwd.getpwall()):
            raise Refused(f"there is no user {self.user}")
        self.plan()
        folders = [*self.folders(self.state), *self.folders(self.kept)]
        for folder in (*folders, (self.root / DROP_IN).parent):
            if os.path.lexists(folder) and (folder.is_symlink() or not folder.is_dir()):
                raise Refused(f"{folder} is not a folder")
        users = (self.repo / "units/sysusers.conf").read_text()
        for minor in sorted(self.minors):
            if f"u wangcoin-m{minor} " not in users:
                users += f'u wangcoin-m{minor} - "wangcoin miner, card {minor}"'
                users += " / /usr/sbin/nologin\n"
        remove(self.staging)  # of a run that was killed
        self.staging.mkdir(0o700)
        try:
            (self.staging / "sysusers.conf").write_text(users)
            for folder in ("bin", "miners"):
                (self.staging / folder).mkdir()
            source = self.staging / "gputest.c"
            source.write_bytes(self.files[f"{OPT}/lib/gputest.c"][0])
            words = ["-O2", "-Wall", "-Werror", "-o", self.staging / "bin/gputest"]
            must("/usr/bin/gcc", *words, source, "-ldl")
            # Without an installation, a miner that is there is left of a killed run.
            keep = state == self.state
            for folder, miner in self.miners.items():
                self._miner(folder, *miner, keep)
            for name, program in self.programs.items():
                self._program(name, program, keep)
            self.refuse_other_miners()
            if self.real:
                # A power cut could leave a miner without its content, which nobody
                # would notice: an installed one is kept if its .sha256 is right.
                must("/usr/bin/sync", "-f", self.staging)
            yield
        finally:
            remove(self.staging)

    def _miner(self, folder, archive, sha256, profile: str, keep: bool) -> None:
        there = self.opt / "miners" / folder
        if keep and os.path.lexists(there):
            mark = there.with_name(f"{folder}.sha256")
            if there.is_symlink() or mark.is_symlink():
                raise Refused(f"{there} or its .sha256 is a link")
            if not mark.is_file() or mark.read_text() != f"{sha256}\n":
                raise Refused(f"profile {profile}: another {there} is installed")
            return
        try:
            new = self.staging / "miners" / folder
            unpack(self.local / "miners" / archive, sha256, new)
        except Refused as error:
            raise Refused(f"profile {profile}: {error}") from None

    def _program(self, profile: str, program: PurePosixPath, keep: bool) -> None:
        path = program.relative_to(f"/{OPT}")
        there = [self.staging, self.opt] if keep else [self.staging]
        if not any(is_program(folder / path) for folder in there):
            raise Refused(f"profile {profile}: there is no program {program}")

    def fill(self) -> None:
        """Puts everything where it belongs, but /var/lib/wangcoin has its other name."""
        for path in (self.opt, *self.not_kept()):  # of a run that was killed
            remove(path)
        self.place(self.kept)
        (self.kept / "cards").mkdir()
        for minor in self.minors:
            (self.kept / "cards" / str(minor)).touch(0o644)

    def place(self, state: Path) -> None:
        """Everything except the lock files of new cards."""
        if self.real:
            must("/usr/bin/systemd-sysusers", self.staging / "sysusers.conf")
        for folder, owner in self.folders(state).items():
            folder.mkdir(exist_ok=True)
            folder.chmod(0o755)
            if self.real:
                chown(folder, owner)
        (state / "sampler").touch(0o644)  # never replaced: others have it open
        self.forget(state)
        marks = _load(state / MARKS)
        if not self.marks().items() <= marks.items():
            text = json.dumps(marks | self.marks(), indent=1) + "\n"
            self.write(state / MARKS, text.encode(), 0o644)
        # Its source comes later and tells `check` that this one was built from it.
        (self.opt / "lib/gputest.c").unlink(missing_ok=True)
        (self.staging / "bin/gputest").rename(self.opt / "bin/gputest")
        for path, (data, mode) in self.files.items():
            self.write(self.root / path, data, mode)
        # The miners after their .sha256: without one they would not be trusted.
        miners = list((self.staging / "miners").iterdir())
        if miners and state == self.state:  # `update` could not mend an empty one
            self.sync()
        for folder in miners:
            folder.rename(self.opt / "miners" / folder.name)
        for link, target in self.commands().items():
            link.unlink(missing_ok=True)
            link.symlink_to(target)
        # A miner's .sha256 before the miner, so that half of one is never trusted.
        for path in sorted(self.strays(), key=lambda path: path.suffix != ".sha256"):
            remove(path)
            if path.parent.parent == self.opt / "profiles":
                with contextlib.suppress(OSError):
                    path.parent.rmdir()  # once it is empty
        if self.real:
            must("/usr/bin/systemctl", "daemon-reload")
            # Its new settings count from its next start.
            must("/usr/bin/systemctl", "try-restart", JOURNALD)

    def sync(self) -> None:
        """After this, a power cut takes away nothing of what is in its place."""
        if self.real:
            # The folders around our own, which `update` may have to make again.
            places = [self.opt.parent, self.root / UNITS, self.root / "usr/local/bin"]
            must("/usr/bin/sync", "-f", *places, self.state.parent, limit=180)

    def forget(self, state: Path) -> None:
        """What was found for the payout addresses of before."""
        (state / "money/decision.json").unlink(missing_ok=True)
        # How to have a rest paid out.
        file = state / "money/leftovers.json"
        leftovers, over = _load(file), False
        for coin, left in leftovers.items():
            if isinstance(left, dict) and left.get("flush"):
                text = f"{coin}: {left.get('balance')} coins are left at the pool; "
                text += "wait for the next check before you collect them"
                left |= {"flush": None, "text": text}
                over = True
        if over:
            self.rewrite(file, leftovers)

    def marks(self) -> dict[str, str]:
        """Profile -> what stands for its coin, pool and miner."""
        found = {}
        for path, (data, _) in self.files.items():
            if path.startswith(f"{OPT}/profiles/") and path.endswith("/profile.json"):
                profile = json.loads(data)
                if not profile["coin"]:
                    continue
                what = [profile["coin"], profile.get("pool"), profile["miner"]]
                text = json.dumps(what, sort_keys=True).encode()
                found[profile["name"]] = hashlib.sha256(text).hexdigest()
        return found

    def refuse_other_miners(self) -> None:
        """Benchmarks and trials are kept under a profile's name."""
        known = {}
        for file in (self.kept / MARKS, self.state / MARKS):
            if file.exists() and not _load(file):
                raise Refused(f"cannot understand {file}")
            known |= _load(file)
        for name, mark in self.marks().items():
            if known.get(name, mark) != mark:
                raise Refused(
                    f"profile {name} had another coin, pool or miner before: "
                    "give this one a name of its own"
                )

    def rewrite(self, path: Path, value: dict) -> None:
        """A record. It stays its owner's."""
        was = path.stat()
        data = json.dumps(value).encode() + b"\n"
        self.write(path, data, was.st_mode & 0o777, (was.st_uid, was.st_gid))

    def write(self, path: Path, data: bytes, mode: int, owner=None) -> None:
        """The file appears at once, complete and with its owner."""
        path.parent.mkdir(parents=True, exist_ok=True)
        new = temporary(path)
        remove(new)
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
        if owner:
            os.chown(new, *owner)
        elif mode == 0o640 and self.real:  # only for the job that watches the payouts
            chown(new, "root", "wangcoin-money")
        new.chmod(mode)
        new.rename(path)

    def stop_everything(self) -> None:
        if self.real:
            if there := [x for x in ENABLED if (self.root / UNITS / x).exists()]:
                must("/usr/bin/systemctl", "disable", *there)
            run("/usr/bin/systemctl", "stop", "wangcoin*", limit=180)
        # Not trusted: what counts is what is left now.
        end = time.monotonic() + STOP_LIMIT
        while left := self.running() + self.active():
            if time.monotonic() >= end:
                raise Refused(f"did not stop: {left}")
            time.sleep(0.5)

    def active(self) -> str:
        """Units that systemd calls active, and jobs in its queue, such as a start."""
        if not self.real:
            return ""
        ask = ("/usr/bin/systemctl", "--no-legend", "--plain")
        states = "--state=active,activating,deactivating,reloading"
        units = must(*ask, "list-units", states, "wangcoin*")
        return (units + must(*ask, "list-jobs", "wangcoin*")).strip()

    def try_a_job(self) -> None:
        """From now on gpu-job starts jobs through gpu-yield. Without this program's
        locks, as the user and on all cards, one must run."""
        job = [self.gpu_job, "true"]
        if self.real:
            # As a service it ends in time even if this program is killed, and gpu-yield
            # registers it by its cgroup: that cannot count for longer than it runs.
            how = ["--quiet", "--wait", "--pipe", "--collect", "--service-type=exec"]
            how += ["--unit=wangcoin-try", f"--uid={self.user}"]
            how += [f"--property=RuntimeMaxSec={JOB_LIMIT}"]
            how += ["--property=KillSignal=SIGKILL"]
            job = ["/usr/bin/systemd-run", *how, *job]
        try:
            must(*job, limit=JOB_LIMIT)
        except Refused as why:
            error = f"no GPU job would run any more: {self.gpu_job} true: {why}"
            raise Refused(error) from None

    def undo(self, error: BaseException, locks) -> BaseException:
        """Removes what `install` has placed. Returns what is to be raised."""
        try:
            with locks:
                self.take_away()
                self.remove_everything()
        except (Refused, OSError, KeyboardInterrupt, SystemExit) as another:
            left = "To remove the rest, run uninstall"
            if os.path.lexists(self.state):
                left = self.step_aside()
            why = f"{said(error)}. This could not be undone: {said(another)}"
            return Refused(f"{why}. {left}")
        return error

    def step_aside(self) -> str:
        """Without the locks, only gives the folder its other name, so that GPU jobs run
        again. They need to find it only if there is a miner. Beside `untried` there is
        none: wangcoin-start refuses, and it takes the lock that we hold on /opt. Returns
        what is left to do."""
        try:
            self.refuse_unless_off(self.paths)
            self.state.rename(self.kept)
        except (Refused, OSError) as error:
            # With the lock that keeps wangcoin-start away.
            command = f"wangcoin-stop && mv -T {self.state} {self.kept}"
            command = f"sudo flock -n {self.opt.parent} sh -c '{command}'"
            return f"GPU jobs may be refused until you run: {command} ({error})"
        return "GPU jobs run as before. To remove the rest, run uninstall later"

    def take_away(self) -> None:
        """After this /var/lib/wangcoin does not exist, and no job has a card's lock or a
        registration. None can get one: gpu-yield looks at the path again once it has a
        card's lock, finds it gone and waits for the admission lock, which we hold."""
        if installed := self.state.exists():
            paths = self.paths
        else:  # what a killed run has left there switches nothing on
            paths = self.kept_paths
            (self.kept / "enabled").unlink(missing_ok=True)
        with self.locked(sorted((paths.state / "cards").glob("*")), CARDS_LIMIT):
            self.refuse_unless_off(paths)
            end = time.monotonic() + CARDS_LIMIT
            while True:
                try:
                    self.refuse_reserved(paths)
                    break
                except Refused:  # its last process can be about to end
                    if time.monotonic() >= end:
                        raise
                time.sleep(0.1)
            if installed:
                self.state.rename(self.kept)

    def remove_everything(self) -> None:
        if self.real:
            run("/usr/bin/systemctl", "reset-failed", "wangcoin*")
            # Without miners it goes on, to forget in time what they wrote.
            must("/usr/bin/systemctl", "stop", JOURNALS, limit=180)
        for path in self.our_units():
            remove(path)
        if self.real:
            must("/usr/bin/systemctl", "daemon-reload")
        for path in self.ours():  # last, so that a failed reload can be repeated
            if path != self.etc:
                remove(path)
        self.remove_empty_kept()
        remove(self.etc)  # a next `uninstall` may have to read it

    def remove_empty_kept(self) -> None:
        marks = self.kept / MARKS  # no record by itself
        no_records = (marks, temporary(marks))
        if all(path.is_dir() or path in no_records for path in self.kept.rglob("*")):
            remove(self.kept)


def installer_for(action: str, repo: Path, local: Path, root: Path, real: bool):
    """`uninstall` can go by the installed host.json, if the repository's is no use."""
    try:
        installer = Installer(repo, local, root, real)
        if action != "uninstall" or installer.usable():
            return installer
        why = f"{local / 'host.json'} names a file that does not exist"
    except (Refused, OSError) as error:
        if action != "uninstall":
            raise
        installer, why = None, error
    with contextlib.suppress(Refused, OSError):
        installed = Installer(repo, root / "etc/wangcoin", root, real)
        if installer is None or installed.usable():
            print(f"{why}: using /etc/wangcoin/host.json", file=sys.stderr)
            return installed
    if installer is None:
        raise why
    return installer


def main(argv: list[str]) -> int:
    repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__
    )
    parser.add_argument("action", choices=("install", "update", "uninstall", "check"))
    parser.add_argument("--local", type=Path, default=repo / "local", metavar="DIR")
    parser.add_argument("--root", type=Path, default=Path("/"), help="for tests")
    parser.add_argument("--no-systemd", action="store_true", help="for tests")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if (root == Path("/")) == args.no_systemd:
        parser.error("--root and --no-systemd go together")
    if not args.no_systemd and os.geteuid() != 0:
        parser.error("run it with sudo")

    os.umask(0o022)
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda number, _: sys.exit(128 + number))
    try:
        real = not args.no_systemd
        installer = installer_for(args.action, repo, args.local, root, real)
        found = getattr(installer, args.action)()
    except (Refused, OSError) as error:
        print(f"{args.action}: {error}", file=sys.stderr)
        return 2
    if args.action == "uninstall":
        print(UNINSTALLED)
        return 0
    for line in found or ():
        print(line)
    if os.path.lexists(installer.state):
        enabled = os.path.lexists(installer.enabled)
        print(f"installed, {'enabled' if enabled else 'disabled'}")
    return 2 if found else 0


UNINSTALLED = """removed, except for
/var/lib/wangcoin.kept: the records, if there are any; `install` takes them back
the users wangcoin-*, who own some of them
/etc/credstore/wangcoin-kraken, if a Kraken key was saved. To delete it:
    sudo rm /etc/credstore/wangcoin-kraken"""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
