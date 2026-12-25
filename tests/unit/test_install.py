"""The installer, on a repository and a host that are temporary folders."""

import contextlib
import grp
import hashlib
import io
import itertools
import json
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
import zipfile
from pathlib import Path

import pytest
from conftest import GPUS, Host, uuid

import install
from wangcoin import cards

REPO = Path(__file__).resolve().parents[2]
GPU_YIELD = REPO / "local/proposals/files/gpu-yield"  # not in the public repository
LOCKS = ("run", "transcription", "owner", "maintenance", "admission")
KEPT = "var/lib/wangcoin.kept"  # what /var/lib/wangcoin is called when not installed
MINER = "/opt/wangcoin/miners/miner-1.0"
# In pieces, or they would look like mail addresses.
JOURNALD = "systemd-journald@" + "wangcoin.service"
JOURNALS = "systemd-journald*@" + "wangcoin.*"  # its sockets, too
JOURNAL = "etc/systemd/journald@" + "wangcoin.conf"
FREE = subprocess.CompletedProcess([], 1, "", "")
BUSY = subprocess.CompletedProcess([], 0, " 4242", "/dev/nvidia0:")
CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
REAL_RUN = install.run


def address(prefix="tst") -> str:
    """A made-up bech32m address of witness version 1; the program is all zeros."""
    head = [ord(c) >> 5 for c in prefix] + [0] + [ord(c) & 31 for c in prefix]
    data = [1] + [0] * 52
    check = 1
    for value in head + data + [0] * 6:
        top, check = check >> 25, (check & 0x1FFFFFF) << 5 ^ value
        for i, generator in enumerate(
            (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
        ):
            check ^= generator if top >> i & 1 else 0
    check ^= 0x2BC830A3
    data += [check >> 5 * (5 - i) & 31 for i in range(6)]
    return f"{prefix}1" + "".join(CHARSET[value] for value in data)


def entry(name, data=b"", **attributes):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for key, value in attributes.items():
        setattr(info, key, value)
    return info, data


GOOD = (
    entry("kit", type=tarfile.DIRTYPE, mode=0o700),
    entry("kit/miner", b"#!/bin/sh\n", mode=0o4711, uid=1234, uname="daemon"),
    entry("kit/doc/readme", b"hello\n", mode=0o666),
    entry("kit/helper", mode=0o650),  # not its owner may run it, but its group
    entry("kit/link", type=tarfile.SYMTYPE, linkname="miner"),
)


class Site(Host):
    """A repository with its local/ folder, and a host it is not installed on yet."""

    def __init__(self, tmp: Path):
        self.serial = itertools.count()
        self.repo, self.local, self.root = tmp / "repo", tmp / "local", tmp / "root"
        self.calls: list[list[str]] = []  # helper commands of the installer
        self.owners: dict[str, tuple] = {}  # path -> what it gave to whom
        self.fuser, self.jobs, self.units = FREE, [], ""
        self.job = subprocess.CompletedProcess([], 0, "", "")  # what gpu-job answers
        self.on_fuser = self.on_stop = self.on_reload = self.on_job = lambda: None
        self.on_sync = lambda: None
        self._repository()
        self._host(tmp)
        self.paths = self.installer().paths
        self.state, self.kept = self.at("var/lib/wangcoin"), self.at(KEPT)
        for slot, (letter, minor) in GPUS.items():
            self.gpu(slot, uuid(letter), minor)

    def _repository(self):
        src = self.repo / "src"
        shutil.copytree(REPO / "units", self.repo / "units")
        shutil.copytree(REPO / "src/bin", src / "bin")
        package = src / "wangcoin"
        package.mkdir()
        for name in ("__init__", "cards", "payout", "sources", "sampler"):
            shutil.copy(REPO / f"src/wangcoin/{name}.py", package)
        (package / "__pycache__").mkdir()
        (package / "__pycache__/cards.cpython-312.pyc").write_bytes(b"\0")
        for name in ("wangcoin/controller.py", "wangcoin/market.py"):
            self.program(src / name)
        for name in ("start", "stop", "status"):
            self.program(src / f"bin/wangcoin-{name}")
        shutil.copy(REPO / "src/install.py", src)
        (src / "bin/.launch.swp").touch()  # of an editor
        (src / "gpu").mkdir()
        (src / "gpu/gputest.c").write_text("int main(void) { return 64; }\n")
        (self.repo / "profiles").mkdir()
        self.profile("fake")
        (self.local / "payout").mkdir(parents=True)
        (self.local / "miners").mkdir()

    def _host(self, tmp):
        folders = ("dev", "etc/systemd/system", "opt", "proc", "sys/fs/cgroup")
        for folder in (*folders, "sys/module/nvidia", "proc/driver/nvidia/gpus"):
            (self.root / folder).mkdir(parents=True)
        for folder in ("var/lib/dpkg", "usr/local/bin", "run"):
            (self.root / folder).mkdir(parents=True)
        for name in ("0", "1", "2", "3", "ctl", "-uvm"):
            (self.root / f"dev/nvidia{name}").touch()
        for name in ("var/lib/dpkg/lock", "var/lib/dpkg/lock-frontend", "proc/locks"):
            (self.root / name).touch()
        (self.root / "sys/fs/cgroup/cgroup.controllers").write_text("cpu memory\n")
        (tmp / "locks").mkdir()
        self.locks = {name: tmp / f"locks/{name}.lock" for name in LOCKS}
        for lock in self.locks.values():
            lock.touch()
        (tmp / "bin").mkdir()
        self.gpu_job = tmp / "bin/gpu-job"
        self.program(tmp / "bin/gpu-yield")
        self.program(self.gpu_job, '# through gpu-yield\nexec "$@"\n')
        self.host = {
            "user": "daemon",  # any that exists here
            "gpu_yield": str(tmp / "bin/gpu-yield"),
            "claims": str(tmp / "claims"),
            "pause": "/pause",
            "alert": ["/bin/alert", "us"],
            "install_locks": [str(lock) for lock in self.locks.values()],
            "profiles": ["fake"],
            "supplies": [],
        }
        self.save_host()

    @staticmethod
    def program(path: Path, text=""):
        path.write_text(f"#!/bin/sh\n{text}")
        path.chmod(0o755)

    def save_host(self, **changes):
        self.host |= changes
        (self.local / "host.json").write_text(json.dumps(self.host))

    def profile(self, name, /, **changes):
        fake = {
            "name": name,
            "coin": None,
            "miner": None,
            "argv": ["/opt/wangcoin/bin/gputest", "mine", "--children", "3"],
            "endpoints": {"one": "one.example:443"},
        }
        file = self.repo / f"profiles/{name}.json"
        file.write_text(json.dumps(fake | changes))

    def real_profile(self, name="coin-pool-miner", /, file=None, **miner):
        """A profile with a coin, a payout record and a miner; uses it at once."""
        file = file or self.archive(*GOOD)
        miner = {
            "dir": "miner-1.0",
            "archive": file.name,
            "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "argv": [
                f"{MINER}/kit/miner",
                "-u",
                "@ADDRESS@",
                "-w",
                "@WORKER@",
                "",
                "a b",
            ],
        } | miner
        pool = {"pool": "pool.example:3360"}
        self.profile(
            name, coin="coin", miner=miner, address_prefix="tst", endpoints=pool
        )
        record = {"address": address()}
        (self.local / "payout/coin.json").write_text(json.dumps(record))
        self.save_host(profiles=["fake", name])

    def archive(self, *entries, name="miner.tar.xz") -> Path:
        file = self.local / "miners" / name
        with tarfile.open(file, f"w:{name.rpartition('.')[2]}") as tar:
            for info, data in entries:
                tar.addfile(info, io.BytesIO(data))
        return file

    # --- the installer, with a systemd, a fuser and a chown that only take notes

    def installer(self):
        return install.Installer(self.repo, self.local, self.root)

    def run(self, *argv, limit=0):
        self.calls.append([Path(argv[0]).name, *map(str, argv[1:])])
        match self.calls[-1][:2]:
            case ["gcc", *_]:
                return REAL_RUN(*argv)
            case ["fuser", *_]:
                self.on_fuser()
                return self.fuser
            case ["sync", *_]:
                self.on_sync()
                if not all(Path(place).exists() for place in argv[2:]):
                    return subprocess.CompletedProcess(argv, 1, "", "error opening")
            case ["systemd-run", *_]:
                self.on_job()
                return self.job
            case ["systemctl", "stop"] if "wangcoin*" in argv:
                self.on_stop()
            case ["systemctl", "daemon-reload"]:
                self.on_reload()
            case ["systemctl", "--no-legend"] if "list-jobs" in argv:
                said = self.jobs.pop(0) if self.jobs else ""
                return subprocess.CompletedProcess(argv, 0, said, "")
            case ["systemctl", "--no-legend"]:
                return subprocess.CompletedProcess(argv, 0, self.units, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def chown(self, path, user, group=None):
        name = str(path.relative_to(self.root)).replace(".new", "").replace("/.", "/")
        self.owners[name] = (user, group)

    def belongs(self, path, user, group=None):
        name = str(path.relative_to(self.root))
        return self.owners.get(name, (user, group)) == (user, group)

    def called(self, *start) -> list[list[str]]:
        return [call for call in self.calls if call[: len(start)] == list(start)]

    # --- the state of the host

    def at(self, path: str) -> Path:
        return self.root / path

    def tree(self) -> dict:
        """Everything on the host: path -> mode, and a file's content and inode."""
        found = {}
        for path in sorted(self.root.rglob("*")):
            info = path.lstat()
            more = (
                (path.read_bytes(), info.st_ino) if stat.S_ISREG(info.st_mode) else ()
            )
            found[str(path.relative_to(self.root))] = (oct(info.st_mode), *more)
        return found

    def hold(self, where, **more):
        """Also in a folder that an interrupted run has left under its other name."""
        paths = self.paths
        if not self.state.exists():
            self.paths = self.changed(state=self.kept)
        try:
            return super().hold(where, **{"boot": paths.boot_id} | more)
        finally:
            self.paths = paths

    def claim(self, boot: str):
        """Of a service whose GPU work goes on when its own processes have ended."""
        folder = Path(self.host["claims"])
        folder.mkdir()
        (folder / "service").write_text(f"{boot}\nhow to end it\n")

    def miner(self, running: bool):
        for path in ("", f"/{cards.miner_unit(2)}"):
            self.cgroup(f"/wangcoin.slice{path}", running)

    def flock_process(self, age: float):
        """A process called flock that started `age` seconds after gpu-job changed."""
        up = time.clock_gettime(time.CLOCK_BOOTTIME)
        start = self.gpu_job.stat().st_ctime + age - time.time() + up
        ticks = int(start * os.sysconf("SC_CLK_TCK"))
        folder = self.at("proc/77")
        folder.mkdir()
        (folder / "comm").write_text("flock\n")
        zeros = " ".join("0" * 18)
        (folder / "stat").write_text(f"77 (a) b) S {zeros} {ticks} 0\n")


@pytest.fixture
def site(tmp_path, monkeypatch):
    site = Site(tmp_path)
    monkeypatch.setattr(install, "run", site.run)
    monkeypatch.setattr(install, "chown", site.chown)
    monkeypatch.setattr(install, "belongs", site.belongs)
    monkeypatch.setattr(install, "CARDS_LIMIT", 0.3)
    before = os.umask(0o022)  # as main() sets it
    yield site
    os.umask(before)


@pytest.fixture
def installed(site):
    site.installer().install()
    site.calls.clear()
    site.owners.clear()
    return site


@pytest.fixture
def grown(installed):
    """An installed host that has got a fifth card."""
    installed.gpu("0000:4e:00", uuid("e"), 4)
    return installed


def names(folder: Path) -> str:
    return " ".join(sorted(os.listdir(folder)))


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def whole(site, state: Path):
    """What a GPU job needs to find, if it finds the folder at all."""
    assert set(names(state).split()) >= {"cards", "holds", "money", "sampler", "state"}
    minors = " ".join(map(str, sorted(cards.gpu_minors(site.paths).values())))
    assert names(state / "cards") == minors
    assert names(state / "holds") == f"{minors} maintenance"
    assert names(state / "state").startswith("gpu-error")
    assert (state / "state/residue").is_dir()
    for path in (state, *(path for path in state.rglob("*") if path.is_dir())):
        assert mode_of(path) == 0o755, path


def refuses(action, *why):
    with pytest.raises(install.Refused) as refused:
        action()
    for text in why:
        assert text in str(refused.value)


# --- install: what ends up where


def test_install(site):
    site.installer().install()
    state = KEPT  # it gets its name once it is complete
    root, user = ("root", None), ("daemon", None)
    folders = {
        state: root,
        f"{state}/holds": root,
        f"{state}/holds/maintenance": user,
        **{f"{state}/holds/{minor}": user for minor in range(4)},
        f"{state}/state": user,
        f"{state}/state/residue": user,
        f"{state}/state/gpu-error": user,
        f"{state}/money": ("wangcoin-money", None),
        "etc/wangcoin": root,
        "etc/wangcoin/payout": root,
        **{
            f"opt/wangcoin{folder}": root
            for folder in ("", "/bin", "/endpoints", "/etc", "/lib", "/lib/wangcoin")
        },
        **{
            f"opt/wangcoin/{folder}": root
            for folder in ("miners", "profiles", "profiles/fake")
        },
    }
    assert site.owners == folders
    assert not site.kept.exists()
    folders = [folder.replace(".kept", "") for folder in folders]
    state = "var/lib/wangcoin"
    for folder in (*folders, f"{state}/cards"):
        assert stat.S_IMODE(site.at(folder).lstat().st_mode) == 0o755, folder
    for file in ("sampler", "cards/0", "cards/1", "cards/2", "cards/3"):
        assert mode_of(site.at(f"{state}/{file}")) == 0o644
    assert names(site.at(f"{state}/cards")) == "0 1 2 3"
    assert names(site.at(state)) == "cards holds money sampler state"
    assert json.loads(site.at("etc/wangcoin/host.json").read_text()) == site.host


def test_code(site):
    site.installer().install()
    opt = site.at("opt/wangcoin")
    assert names(opt) == "bin endpoints etc lib miners profiles"
    for name in ("launch", "forward", "gputest", "wangcoin-stop"):
        assert mode_of(opt / "bin" / name) == 0o755
    assert not (opt / "bin/.launch.swp").exists()
    code = (opt / "lib/wangcoin/cards.py").read_bytes()
    assert code == (site.repo / "src/wangcoin/cards.py").read_bytes()
    assert mode_of(opt / "lib/wangcoin/cards.py") == 0o644
    assert mode_of(opt / "lib/wangcoin/market.py") == 0o755
    assert not (opt / "lib/wangcoin/__pycache__").exists()
    assert REAL_RUN(opt / "bin/gputest").returncode == 64
    assert (opt / "profiles/fake/argv").read_text() == (
        "/opt/wangcoin/bin/gputest\nmine\n--children\n3\n"
    )
    link = site.at("usr/local/bin/wangcoin-status")
    assert os.readlink(link) == "/opt/wangcoin/bin/wangcoin-status"
    commands = sorted(path.name for path in (REPO / "src/bin").glob("wangcoin-*"))
    assert names(link.parent).split() == commands


def test_nothing_is_enabled_or_started(site):
    site.installer().install()
    assert not site.at("var/lib/wangcoin/enabled").exists()
    assert site.called("systemctl") == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "try-restart", JOURNALD],  # only if it runs
    ]


def test_one_user_per_card(site):
    """The repository's list ends with card 3."""
    site.gpu("0000:4e:00", uuid("e"), 4)
    seen = []
    site.on_reload = lambda: seen.append(
        site.at("opt/wangcoin.staging/sysusers.conf").read_text()
    )
    site.installer().install()
    assert len(site.called("systemd-sysusers")) == 1
    users = re.findall(r"^u (wangcoin-m\d)", seen[0], re.MULTILINE)
    assert users == [f"wangcoin-m{minor}" for minor in range(5)]
    assert site.at("var/lib/wangcoin/holds/4").is_dir()


def test_endpoints(site):
    site.profile("other", endpoints={"a": "a.example:3360", "z": "one.example:444"})
    site.save_host(profiles=["fake", "other"])
    site.installer().install()
    opt, units = site.at("opt/wangcoin"), site.at("etc/systemd/system")
    assert (opt / "etc/hosts").read_text() == (
        "127.0.0.1 localhost\n127.1.0.1 a.example\n127.1.0.2 one.example\n"
    )
    assert (opt / "endpoints/a").read_text() == "a.example 3360\n"
    listens = {
        name: re.search(
            r"^ListenStream=(.*)$",
            (units / f"wangcoin-fwd-{name}@.socket").read_text(),
            re.MULTILINE,
        )[1]
        for name in ("a", "one", "z")
    }
    # one address per host name, since the hosts file can give only one
    assert listens == {
        "a": "127.1.0.1:3360",
        "one": "127.1.0.2:443",
        "z": "127.1.0.2:444",
    }
    drop_in = (units / "wangcoin-miner@.service.d/endpoints.conf").read_text()
    sockets = "wangcoin-fwd-a@%i.socket wangcoin-fwd-one@%i.socket"
    sockets += " wangcoin-fwd-z@%i.socket"
    assert drop_in.splitlines()[-3:] == [
        "[Unit]",
        f"Requires={sockets}",
        f"After={sockets}",
    ]
    service = (units / "wangcoin-fwd-a@.service").read_text()
    assert "\nExecStart=/opt/wangcoin/bin/forward a %i\n" in service


def test_systemd_accepts_the_units(site, tmp_path):
    site.real_profile()
    site.installer().install()
    units = site.at("etc/systemd/system")
    files = [path for path in units.glob("wangcoin*") if path.is_file()]
    assert len(files) == 11
    controller = (units / "wangcoin.service").read_text()
    assert "\nUser=daemon\n" in controller  # of host.json
    for file in files:
        text = file.read_text()
        assert not re.search("@[A-Z]+@", text)
        file.write_text(re.sub(r"^User=.*$", "User=daemon", text, flags=re.MULTILINE))
        assert mode_of(file) == 0o644
    env = {"PATH": "/usr/bin:/bin", "SYSTEMD_UNIT_PATH": f"{units}:"}
    done = subprocess.run(
        ["systemd-analyze", "verify", *files],
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    allowed = re.compile(r".*: Command /opt/wangcoin/\S+ is not executable: .*")
    said = (done.stdout + done.stderr).splitlines()
    assert [line for line in said if not allowed.fullmatch(line)] == []


def test_a_second_install_refuses(installed):
    before = installed.tree()
    refuses(installed.installer().install, "already installed", "update")
    assert installed.tree() == before


def test_an_interrupted_update_is_not_current(installed, monkeypatch):
    """`check` must not take the old gputest for the new one."""
    source = installed.repo / "src/gpu/gputest.c"
    source.write_text(source.read_text() + "/* new */\n")
    rename = Path.rename

    def interrupted(old, new):
        rename(old, new)
        if new.name == "gputest":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupted)
        with pytest.raises(KeyboardInterrupt):
            installed.installer().update()
    source.write_text(source.read_text().replace("/* new */\n", ""))
    assert installed.installer().check() == [
        "missing: /opt/wangcoin/lib/gputest.c",
        "unfinished, run update again: /var/lib/wangcoin/updating",
    ]
    installed.installer().update()
    assert installed.installer().check() == []


@pytest.mark.parametrize("action", ["update", "uninstall"])
@pytest.mark.parametrize(
    "file",
    [
        "etc/systemd/system/.wangcoin.service.new",
        "etc/systemd/.journald@" + "wangcoin.conf.new",
        "etc/systemd/system/wangcoin-miner@.service.d/.endpoints.conf.new",
        "etc/wangcoin/payout/.old.json.new",
        "opt/wangcoin/lib/.gputest.c.new",
    ],
)
def test_the_temporary_file_of_a_killed_run_goes(installed, action, file):
    installed.at(file).touch()
    assert installed.installer().check() == [f"not in the repository: /{file}"]
    getattr(installed.installer(), action)()
    assert not installed.at(file).exists()


def test_an_uninstall_with_a_failed_reload_can_be_repeated(installed):
    def fail():
        raise install.Refused("daemon-reload")

    installed.on_reload = fail
    refuses(installed.installer().uninstall, "daemon-reload")
    installed.on_reload = lambda: None
    installed.calls.clear()
    installed.installer().uninstall()
    assert installed.called("systemctl", "daemon-reload")
    assert kept(installed) == []


def test_it_appears_complete_and_under_the_locks(site, monkeypatch):
    seen, rename = [], Path.rename

    def look(new):
        free = [cards.lock_is_free(lock) for lock in site.locks.values()]
        seen.append((new, site.state.exists(), free))

    def renamed(old, new):
        if site.state in (old, new):
            assert old == site.kept
            whole(site, old)
            assert (old / "untried").exists()
            look("before")
            assert site.at("etc/systemd/system/wangcoin.service").exists()
            assert site.called("systemctl", "daemon-reload")
        rename(old, new)
        if new == site.state:
            look("after")

    monkeypatch.setattr(Path, "rename", renamed)
    site.on_fuser = lambda: look("GPUs")
    site.on_job = lambda: look("job")
    site.installer().install()
    assert not (site.state / "untried").exists()
    assert seen == [
        ("GPUs", False, [False] * 5),
        ("before", False, [False] * 5),
        ("after", True, [False] * 5),
        ("job", True, [True] * 5),
    ]


def test_a_failed_install_is_undone_under_the_locks(site, monkeypatch):
    seen, before = [], site.tree()

    def fail():
        site.on_reload = lambda: seen.append(cards.lock_is_free(site.locks["run"]))
        raise OSError("no space")

    site.on_reload = fail
    with pytest.raises(OSError, match="no space"):
        site.installer().install()
    assert seen == [False]
    assert site.tree() == before and site.called("systemd-run") == []
    site.installer().install()


def test_an_install_that_cannot_be_undone_says_so(site):
    def fail():
        raise install.Refused("daemon-reload")

    site.on_reload = fail
    refuses(site.installer().install, "daemon-reload", "undone", "run uninstall")
    assert not site.state.exists()
    site.on_reload = lambda: None
    site.installer().uninstall()
    assert kept(site) == []


def test_a_state_folder_that_is_a_link_is_refused(site, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    state = site.kept / "state"
    state.parent.mkdir()
    for make in (lambda: state.symlink_to(tmp_path / "elsewhere"), state.touch):
        make()
        before = site.tree()
        refuses(site.installer().install, "is not a folder")
        assert site.tree() == before and site.calls == []
        state.unlink()


def test_a_placeholder_without_a_value(site):
    file = site.repo / "units/wangcoin-new.service"
    file.write_text("[Service]\nExecStart=@NEW@\n")
    refuses(site.installer().install, "@NEW@")


@pytest.mark.parametrize(
    "name", ["ssh.service", "wangcoin.d.timer", "a wangcoin.slice"]
)
def test_a_unit_that_is_not_ours_by_its_name(site, name):
    """It would replace one of the host's, and uninstall would not know it."""
    (site.repo / f"units/{name}").write_text("[Unit]\n")
    before = site.tree()
    refuses(site.installer().install, name)
    assert site.tree() == before


def test_the_miners_journal(site):
    """Its settings, where systemd looks for those of the name that the unit gives."""
    site.installer().install()
    unit = site.at("etc/systemd/system/wangcoin-miner@.service").read_text()
    assert "\nLogNamespace=wangcoin\n" in unit
    settings = (site.repo / "units/journald.conf").read_bytes()
    assert site.at(JOURNAL).read_bytes() == settings and b"\n[Journal]\n" in settings
    assert mode_of(site.at(JOURNAL)) == 0o644
    seen = []
    (site.repo / "units/journald.conf").write_text("[Journal]\nSystemMaxUse=9M\n")
    assert check(site) == [f"differs: /{JOURNAL}"]
    site.calls.clear()
    site.on_reload = lambda: seen.append(site.at(JOURNAL).read_text())
    site.installer().update()  # it reads them only at its start
    assert "SystemMaxUse=9M" in seen[0]
    assert site.called("systemctl")[-1] == ["systemctl", "try-restart", JOURNALD]


def test_uninstall_ends_the_miners_journal(installed, monkeypatch):
    """It would go on without miners, to forget in time what they wrote."""
    ours = ["var/log/journal/0123.wangcoin", "run/log/journal/0123.wangcoin"]
    ours += ["run/systemd/journal.wangcoin"]
    others = ["var/log/journal/0123", "run/systemd/journal", "run/log/journal/0123.x"]
    for folder in (*ours, *others):
        installed.at(folder).mkdir(parents=True)
        (installed.at(folder) / "system.journal").touch()
    seen, run = [], installed.run

    def stop(*argv, **more):
        if [*argv[1:]] == ["stop", JOURNALS]:
            seen.append([installed.at(folder).exists() for folder in ours])
        return run(*argv, **more)

    monkeypatch.setattr(install, "run", stop)
    installed.installer().uninstall()
    assert seen == [[True] * 3]
    assert kept(installed) == []
    for folder in others:
        assert names(installed.at(folder)) == "system.journal"


# --- when it refuses


def held(site, name):
    return Host.locked(site, site.locks[name], shared=True)


def dpkg_holds(name):
    def use(site):
        info = site.at(f"var/lib/dpkg/{name}").stat()
        major, minor = os.major(info.st_dev), os.minor(info.st_dev)
        lock = (
            f"1: POSIX  ADVISORY  WRITE 9 {major:02x}:{minor:02x}:{info.st_ino} 0 EOF\n"
        )
        site.at("proc/locks").write_text(lock)

    return use, "package transaction"


def result(code, out="", err=""):
    return lambda site: setattr(
        site, "fuser", subprocess.CompletedProcess([], code, out, err)
    )


IN_USE = {
    "a GPU": (result(0, " 4242", "/dev/nvidia0:"), "4242"),
    "fuser fails": (result(1, "", "Cannot stat file"), "cannot tell"),
    "fuser is killed": (result(-9), "cannot tell"),
    "fuser says nothing": (result(0), "cannot tell"),
    "packages": dpkg_holds("lock"),
    "a front end for packages": dpkg_holds("lock-frontend"),
    "a job of the old gpu-job": (lambda site: site.flock_process(-60), "77"),
    "a registration": (lambda site: job_on(site, "3"), "card 3"),
    "a broken registration": (lambda site: site.hold(3).write_text(""), "card 3"),
    "a GPU claim": (lambda site: site.claim(site.paths.boot_id), "claim"),
    "maintenance": (lambda site: job_on(site, "maintenance"), "maintenance"),
}


def job_on(site, place) -> None:
    job = "/user.slice/gpu-yield-7-ab.scope"
    site.cgroup(job, True)
    site.hold(place, target=job)


def before_install(site):
    """Registrations can be there without an installation: `uninstall` was killed."""
    for place in ("3", "maintenance"):
        (site.kept / f"holds/{place}").mkdir(parents=True)


@pytest.mark.parametrize("lock", LOCKS)
def test_install_refuses_while_a_lock_is_held(site, lock):
    before = site.tree()
    with held(site, lock):
        refuses(site.installer().install, str(site.locks[lock]))
    assert site.tree() == before
    site.installer().install()


@pytest.mark.parametrize("lock", LOCKS)
def test_install_refuses_without_a_lock_file(site, lock):
    before = site.tree()
    site.locks[lock].unlink()
    refuses(site.installer().install, str(site.locks[lock]))
    assert site.tree() == before
    assert not site.locks[lock].exists()


@pytest.mark.parametrize("name", IN_USE)
def test_install_refuses_while_in_use(site, name):
    use, why = IN_USE[name]
    before_install(site)
    use(site)
    before = site.tree()
    refuses(site.installer().install, why)
    assert site.tree() == before


def test_nothing_slow_happens_under_the_locks(site):
    """The compiler and the archives come first."""
    site.real_profile()
    site.fuser = BUSY
    refuses(site.installer().install, "4242")
    names = [call[0] for call in site.calls]
    assert names == ["gcc", "sync", "fuser"]


@pytest.mark.parametrize("cgroup", install.CGROUPS)
def test_install_refuses_beside_something_of_ours(site, cgroup):
    """Left over by an uninstall that was killed, or by hand."""
    site.cgroup(cgroup, True)
    before = site.tree()
    refuses(site.installer().install, cgroup)
    assert site.tree() == before


def test_a_newer_flock_is_no_obstacle(site):
    site.flock_process(60)
    site.installer().install()


def test_a_claim_from_before_the_boot_is_no_obstacle(site):
    site.claim("99999999-2222-3333-4444-555555555555")
    site.installer().install()


def test_an_ended_registration_is_no_obstacle(site):
    before_install(site)
    site.hold(3)  # its cgroup does not exist
    site.installer().install()


def test_fuser_gets_every_device_file(site):
    site.installer().install()
    nodes = ["-uvm", "0", "1", "2", "3", "ctl"]
    assert site.called("fuser") == [
        ["fuser", *(str(site.at(f"dev/nvidia{node}")) for node in nodes)]
    ]


def test_without_device_files_nobody_can_tell(site):
    for node in site.at("dev").iterdir():
        node.unlink()
    refuses(site.installer().install, "/dev/nvidia")


def test_no_driver(site):
    shutil.rmtree(site.at("proc/driver/nvidia/gpus"))
    refuses(site.installer().install, "no GPU")


def test_gpu_yield_must_be_there_first(site):
    before = site.tree()
    site.program(site.gpu_job, "exec flock -s lock $@\n")
    refuses(site.installer().install, str(site.gpu_job))
    Path(site.host["gpu_yield"]).unlink()
    refuses(site.installer().install, site.host["gpu_yield"])
    assert site.tree() == before and site.calls == []


def test_a_program_that_a_unit_starts_must_be_there(site):
    before = site.tree()
    (site.repo / "src/wangcoin/market.py").chmod(0o644)
    refuses(site.installer().install, "/opt/wangcoin/lib/wangcoin/market.py")
    assert site.tree() == before


def test_two_at_once(site):
    with Host.locked(site, site.at("opt")):
        refuses(site.installer().install, "another install.py")
        refuses(site.installer().update, "another install.py")
        refuses(site.installer().uninstall, "another install.py")


# --- miners, profiles and addresses


def test_a_miner(site):
    site.real_profile()
    site.installer().install()
    opt = site.at("opt/wangcoin")
    sha256 = hashlib.sha256((site.local / "miners/miner.tar.xz").read_bytes())
    assert (opt / "miners/miner-1.0.sha256").read_text() == f"{sha256.hexdigest()}\n"
    assert names(opt / "miners") == "miner-1.0 miner-1.0.sha256"
    kit = opt / "miners/miner-1.0/kit"
    modes = {"": 0o755, "miner": 0o755, "doc": 0o755, "doc/readme": 0o644}
    modes["helper"] = 0o755
    for name, mode in modes.items():
        assert mode_of(kit / name) == mode, name
    assert os.readlink(kit / "link") == "miner"
    assert (opt / "profiles/coin-pool-miner/argv").read_text() == (
        "/opt/wangcoin/miners/miner-1.0/kit/miner\n"
        f"-u\n{address()}\n-w\n@WORKER@\n\na b\n"
    )
    record = site.at("etc/wangcoin/payout/coin.json")
    assert record.read_bytes() == (site.local / "payout/coin.json").read_bytes()
    assert mode_of(record) == 0o640
    assert site.owners["etc/wangcoin/payout/coin.json"] == ("root", "wangcoin-money")


def test_a_miners_files_belong_to_whoever_unpacks_them(site, monkeypatch):
    """Whatever the archive says; the installer runs as root."""
    given = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    for name in ("chown", "lchown"):
        monkeypatch.setattr(os, name, lambda _, *ids: given.append(ids))
    archive = site.archive(*GOOD)
    sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    install.unpack(archive, sha256, site.root / "miner")
    assert given == [(-1, -1)] * len(GOOD)  # nobody is changed


def test_unpacking_passes_over_no_error(site, monkeypatch):
    def fail(*_):
        raise tarfile.ExtractError("could not change mode")

    site.real_profile()
    monkeypatch.setattr(tarfile.TarFile, "chmod", fail)
    refuses(site.installer().install, "coin-pool-miner", "could not change mode")


def link(name, target):
    return entry(name, type=tarfile.SYMTYPE, linkname=target)


BAD_ENTRIES = {
    "a parent folder": entry("../x", b"x"),
    "a parent folder that comes back": entry("kit/../../miner-1.0/x", b"x"),
    "an absolute name": entry("ELSEWHERE/x", b"x"),
    "an absolute link": link("kit/x", "/etc/passwd"),
    "a link out": link("kit/x", "../../../../x"),
    # The folder is renamed later: this one would end up outside it.
    "a link that comes back": link("kit/x", "../../miner-1.0/kit/miner"),
    "a hard link": entry(
        "kit/x", type=tarfile.LNKTYPE, linkname="kit/miner", mode=0o755
    ),
    "a device": entry("kit/x", type=tarfile.CHRTYPE, devmajor=195),
    "a pipe": entry("kit/x", type=tarfile.FIFOTYPE),
}


def bad_archives(site) -> dict:
    zipped = site.local / "miners/miner.zip"
    with zipfile.ZipFile(zipped, "w") as file:
        file.writestr("kit/miner", "x")
    cut = site.archive(*GOOD, name="cut.tar.gz")
    cut.write_bytes(cut.read_bytes()[:-30])
    return {"a zip file": zipped, "a cut archive": cut}


@pytest.fixture(params=["install", "update"])
def action(request, site):
    """`install` on a new host or `update` on one that has only the fake miner."""
    if request.param == "update":
        site.installer().install()
        site.calls.clear()
    return lambda: getattr(site.installer(), request.param)()


def refused_and_unchanged(site, action, *why):
    before = site.tree()
    refuses(action, "coin-pool-miner", *why)
    assert site.tree() == before


@pytest.mark.parametrize("bad", BAD_ENTRIES)
def test_bad_entries(site, action, bad):
    info, data = BAD_ENTRIES[bad]
    name = info.name.replace("ELSEWHERE", str(site.root.parent))
    bad = info.replace(name=name), data
    site.real_profile(file=site.archive(*GOOD, bad))
    refused_and_unchanged(site, action)
    assert not list(site.root.parent.rglob("x"))


@pytest.mark.parametrize("bad", ["a zip file", "a cut archive"])
def test_bad_archives(site, action, bad):
    site.real_profile(file=bad_archives(site)[bad])
    refused_and_unchanged(site, action)


@pytest.mark.parametrize(
    "change",
    [
        {"sha256": "0" * 64},
        {"sha256": "no"},
        {"archive": "missing.tar.gz"},
        {"archive": "../miners/miner.tar.xz"},
        {"dir": "../x"},
        {"dir": ".."},
        {"argv": [f"{MINER}/kit/doc/readme"]},
        {"argv": [f"{MINER}/kit/missing"]},
        {"argv": [f"{MINER}/kit"]},
        {"argv": [f"{MINER}/kit/miner/"]},
        {"argv": [f"{MINER}/../../bin/gputest"]},
        {"argv": ["/opt/wangcoin/bin/gputest"]},
        {"argv": ["/usr/bin/env"]},
        {"argv": ["kit/miner"]},
        {"argv": [f"{MINER}/kit/miner", "two\nlines"]},
        {"argv": []},
        {"argv": None},
    ],
    ids=str,
)
def test_bad_miners(site, action, change):
    site.real_profile(**change)
    refused_and_unchanged(site, action)


@pytest.mark.parametrize(
    "bad",
    [
        address("other"),
        address()[:-1] + ("q" if address()[-1] != "q" else "p"),
        address().upper(),
        "",
        None,
    ],
    ids=["prefix", "letter", "capitals", "empty", "none"],
)
def test_bad_addresses(site, action, bad):
    site.real_profile()
    (site.local / "payout/coin.json").write_text(json.dumps({"address": bad}))
    before = site.tree()
    with pytest.raises(install.Refused) as refused:
        action()
    assert "coin-pool-miner" in str(refused.value)
    assert not bad or bad not in str(refused.value)
    assert site.tree() == before
    assert site.calls == []  # nothing was built


def test_an_address_in_the_wrong_place_is_not_repeated(site):
    file = site.archive(*GOOD, entry("kit/@ADDRESS@", mode=0o755))
    site.real_profile(file=file, argv=[f"{MINER}/kit/@ADDRESS@"])
    with pytest.raises(install.Refused) as refused:
        site.installer().install()
    assert address() not in str(refused.value)


def test_no_payout_record(site, action):
    site.real_profile()
    (site.local / "payout/coin.json").unlink()
    refused_and_unchanged(site, action)


@pytest.mark.parametrize(
    "change",
    [
        {"name": "other"},
        {"endpoints": {"../x": "a.example:1"}},
        {"endpoints": {"x": "a.example"}},
        {"endpoints": {"x": "a.example:0"}},
        {"endpoints": {"x": "a.example:70000"}},
        {"endpoints": {"x": "a b:1"}},
        {"endpoints": {"one": "two.example:443"}},  # the other profile's name
        {"endpoints": {"two": "one.example:443"}},  # one address under two names
        {"endpoints": None},
        {"coin": "../x"},
    ],
    ids=str,
)
def test_bad_profiles(site, change):
    site.profile("coin-pool-miner", **change)
    site.save_host(profiles=["fake", "coin-pool-miner"])
    before = site.tree()
    refuses(site.installer().install)
    assert site.tree() == before


@pytest.mark.parametrize("name", ["missing", "../fake", "Fake", ""])
def test_bad_profile_names(site, name):
    site.save_host(profiles=[name])
    refuses(site.installer().install, "profile")


def test_a_payout_record_is_read_once(site, monkeypatch):
    """Or two profiles, or a miner and the market job, could get two addresses."""
    site.real_profile("a")
    site.real_profile("b")
    site.save_host(profiles=["a", "b"])
    read, seen = Path.read_text, []
    monkeypatch.setattr(Path, "read_text", lambda p: seen.append(p.name) or read(p))
    site.installer().install()
    assert seen.count("coin.json") == 1


def test_two_profiles_can_share_a_miner(site):
    site.real_profile("a")
    site.real_profile("b")
    site.save_host(profiles=["a", "b"])
    site.installer().install()
    assert names(site.at("opt/wangcoin/miners")) == "miner-1.0 miner-1.0.sha256"
    site.real_profile("b", file=site.archive(GOOD[1], name="other.tar.gz"))
    site.save_host(profiles=["a", "b"])
    refuses(site.installer().update, "miner-1.0")


def change(site, name, **changes):
    file = site.repo / f"profiles/{name}.json"
    file.write_text(json.dumps(json.loads(file.read_text()) | changes))


def test_all_profiles_of_a_coin_must_name_one_pool(site, action):
    """The market job knows one pool's threshold, balance and payouts of a coin."""
    site.real_profile("a")
    site.real_profile("b")
    change(site, "a", pool="one")
    change(site, "b", pool="two")
    site.save_host(profiles=["fake", "a", "b"])
    before = site.tree()
    refuses(
        action,
        "profile b: its pool is two, and another profile mines coin at one: all "
        "profiles of a coin must name one pool",
    )
    assert site.tree() == before
    assert site.called("gcc") == []  # nothing was built
    change(site, "a", pool="two")
    action()
    assert site.installer().check() == []


@pytest.mark.parametrize("none", [{}, {"pool": ""}], ids=["left out", "empty"])
@pytest.mark.parametrize(
    ("named", "why"),
    [
        ("a", "it names no pool, and another profile mines coin at two"),
        ("b", "its pool is two, and another profile of coin names no pool"),
    ],
)
def test_a_profile_without_a_pool_beside_one_with_a_pool(site, named, why, none):
    """Either one may be the first. An empty name is no name."""
    site.real_profile("a")
    site.real_profile("b")
    change(site, "b" if named == "a" else "a", **none)
    change(site, named, pool="two")
    site.save_host(profiles=["fake", "a", "b"])
    why = f"profile b: {why}: all profiles of a coin must name one pool"
    refuses(site.installer().install, why)


@pytest.mark.parametrize("empty", ["a", "b"])
def test_an_empty_pool_name_beside_none_is_one_pool(site, empty):
    """Either one may be the first."""
    site.real_profile("a")
    site.real_profile("b")
    change(site, empty, pool="")
    site.save_host(profiles=["fake", "a", "b"])
    site.installer().install()
    assert site.installer().check() == []


def test_two_coins_may_have_two_pools(site):
    site.real_profile("a")
    site.real_profile("b")
    change(site, "a", pool="one")
    change(site, "b", pool="two", coin="other")
    (site.local / "payout/other.json").write_text(json.dumps({"address": address()}))
    site.save_host(profiles=["fake", "a", "b"])
    site.installer().install()
    assert site.installer().check() == []


# --- update


def test_update(installed):
    old = installed.tree()
    package = installed.repo / "src/wangcoin"
    (package / "sampler.py").unlink()
    (package / "cards.py").write_text("new\n")
    installed.profile("other", endpoints={"two": "two.example:1"})
    installed.save_host(profiles=["other"])
    override = installed.at("etc/systemd/system/wangcoin.service.d/mine.conf")
    override.parent.mkdir()
    override.touch()
    with held(installed, "maintenance"), held(installed, "admission"):
        installed.fuser = BUSY  # no new card: no lock is taken, no GPU looked at
        installed.installer().update()
    assert installed.called("fuser") == []
    opt, units = installed.at("opt/wangcoin"), installed.at("etc/systemd/system")
    assert (opt / "lib/wangcoin/cards.py").read_text() == "new\n"
    assert not (opt / "lib/wangcoin/sampler.py").exists()
    assert names(opt / "profiles") == "other"
    assert names(opt / "endpoints") == "two"
    assert sorted(path.name for path in units.glob("wangcoin-fwd-*")) == [
        "wangcoin-fwd-two@.service",
        "wangcoin-fwd-two@.socket",
    ]
    drop_in = (units / "wangcoin-miner@.service.d/endpoints.conf").read_text()
    assert "two" in drop_in and "one" not in drop_in
    assert override.exists()
    assert not installed.at("opt/wangcoin.staging").exists()
    new = installed.tree()
    assert [path for path in old if "var/lib" in path and new[path] != old[path]] == []
    assert installed.called("systemctl", "daemon-reload")


def test_update_leaves_the_lock_files_in_place(installed):
    """Others may hold them, also while nothing of ours runs."""
    files = [installed.state / "sampler", installed.state / "cards/2"]
    with (
        installed.locked(files[0], shared=True),
        installed.locked(files[1], shared=True),
    ):
        installed.installer().update()
        assert [cards.lock_is_free(file) for file in files] == [False, False]


def test_a_new_card_appears_under_the_locks(grown, monkeypatch):
    """All of them are held from before the first look at the GPUs."""
    seen, touch, card = [], Path.touch, grown.state / "cards/4"
    locks = [*grown.locks.values(), grown.state / "sampler"]

    def look():
        assert not any(map(cards.lock_is_free, locks))
        seen.append(card.exists())

    def touched(path, *mode):
        touch(path, *mode)
        if path == card:
            look()

    monkeypatch.setattr(Path, "touch", touched)
    grown.on_fuser = look
    grown.installer().update()
    assert seen == [False, True]


def test_no_new_card_while_somebody_samples(grown):
    sampler = grown.state / "sampler"
    before = grown.tree()
    with grown.locked(sampler):
        refuses(grown.installer().update, str(sampler))
    assert grown.tree() == before


@pytest.mark.parametrize("action", ["install", "update"])
def test_a_card_that_vanishes_meanwhile(grown, action):
    """It gets all of its files or none: a lock file alone would stop every GPU job."""
    if action == "install":
        grown.installer().uninstall()
    slot = grown.paths.gpus / "0000:4e:00.0"
    grown.on_fuser = lambda: shutil.rmtree(slot, ignore_errors=True)
    getattr(grown.installer(), action)()
    assert not slot.exists()
    assert (grown.state / "cards/4").exists() and (grown.state / "holds/4").is_dir()


def test_update_without_endpoints(installed):
    installed.profile("fake", endpoints={})
    installed.installer().update()
    units = installed.at("etc/systemd/system")
    assert not list(units.glob("wangcoin-fwd-*"))
    assert not (units / "wangcoin-miner@.service.d/endpoints.conf").exists()


def test_update_beside_a_running_job(installed):
    """Its registration and its lock stay as they are."""
    file = installed.hold(1, kind="sticky", target="x")
    before = installed.tree()
    with installed.locked(installed.state / "cards/1", shared=True):
        (installed.repo / "src/wangcoin/cards.py").write_text("new\n")
        installed.installer().update()
    code = installed.at("opt/wangcoin/lib/wangcoin/cards.py")
    assert code.read_text() == "new\n"
    after = installed.tree()
    state = [path for path in before if path.startswith("var/lib/wangcoin")]
    assert file.exists() and [x for x in state if after.get(x) != before[x]] == []


@pytest.mark.parametrize("lock", ["lock", "lock-frontend"])
def test_update_refuses_while_packages_change(installed, lock):
    use, why = dpkg_holds(lock)
    use(installed)
    before = installed.tree()
    refuses(installed.installer().update, why)
    assert installed.tree() == before


@pytest.mark.parametrize("why", ["enabled", "miner", "controller", "market", "unknown"])
def test_update_refuses_while_on(installed, why):
    match why:
        case "enabled":
            installed.at("var/lib/wangcoin/enabled").touch()
        case "miner":
            installed.miner(True)
        case "controller":
            installed.cgroup("/system.slice/wangcoin.service", True)
        case "market":
            installed.cgroup("/system.slice/wangcoin-market.service", True)
        case "unknown":
            installed.at("sys/fs/cgroup/cgroup.controllers").unlink()
    before = installed.tree()
    refuses(installed.installer().update)
    assert installed.tree() == before and installed.calls == []


def test_update_looks_again_before_it_replaces_anything(installed, monkeypatch):
    run = installed.run

    def meanwhile(*argv, **more):
        (installed.state / "enabled").touch()
        return run(*argv, **more)

    monkeypatch.setattr(install, "run", meanwhile)
    (installed.repo / "src/wangcoin/cards.py").write_text("new\n")
    refuses(installed.installer().update, "wangcoin-stop")
    code = installed.at("opt/wangcoin/lib/wangcoin/cards.py")
    assert code.read_text() != "new\n"


def test_update_keeps_the_user(installed):
    """With another one, holds/ would change hands, and every GPU job be refused."""
    installed.save_host(user="nobody")
    before = installed.tree()
    refuses(installed.installer().update, "nobody", "daemon")
    assert installed.tree() == before and installed.calls == []


@pytest.mark.parametrize("text", ["", "{}"])
def test_update_mends_the_installed_host_file(installed, text):
    installed.at("etc/wangcoin/host.json").write_text(text)
    installed.installer().update()
    assert check(installed) == []


@pytest.mark.parametrize("text", [None, "", "{}"])
def test_update_keeps_the_user_without_an_installed_host_file(installed, text):
    file = installed.at("etc/wangcoin/host.json")
    file.unlink() if text is None else file.write_text(text)
    installed.at("var/lib/wangcoin/holds/maintenance").rmdir()
    installed.owners["var/lib/wangcoin/holds/2"] = ("nobody", None)
    before = installed.tree()
    refuses(installed.installer().update, "daemon", "holds")
    assert installed.tree() == before and installed.calls == []
    shutil.rmtree(installed.at("var/lib/wangcoin/holds"))  # nobody can tell
    refuses(installed.installer().update, "daemon", "holds")


@pytest.mark.parametrize("folder", ["opt/wangcoin", "etc/wangcoin"])
def test_update_mends_what_is_gone(installed, folder):
    shutil.rmtree(installed.at(folder))
    installed.installer().update()
    assert check(installed) == []


def test_a_command_never_replaces_a_folder(installed):
    link = installed.at("usr/local/bin/wangcoin-stop")
    link.unlink()
    (link / "deep").mkdir(parents=True)
    with pytest.raises(OSError, match="wangcoin-stop"):
        installed.installer().update()
    assert (link / "deep").exists()


@pytest.mark.parametrize("folder", ["money", "state/residue", "holds"])
def test_an_unfinished_installation_with_a_link(installed, tmp_path, folder):
    (installed.state / "untried").touch()
    path = installed.state / folder
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")
    before = installed.tree()
    refuses(installed.installer().install, "is not a folder")
    assert installed.tree() == before


@pytest.mark.parametrize("action", ["install", "uninstall"])
@pytest.mark.parametrize("name", ["var/lib/wangcoin", KEPT])
def test_nothing_behind_a_link_is_removed(installed, tmp_path, action, name):
    """Somebody may have moved the folder to a larger disk, into one with other files."""
    (installed.state / "untried").touch()
    installed.state.rename(tmp_path / "elsewhere")
    (tmp_path / "elsewhere/precious").touch()
    installed.at(name).symlink_to(tmp_path / "elsewhere")
    before = names(tmp_path / "elsewhere")
    refuses(getattr(installed.installer(), action), "is a link")
    assert names(tmp_path / "elsewhere") == before and installed.at(name).is_symlink()


def test_check_names_a_file_in_our_folder_and_a_mask(installed):
    installed.at("opt/wangcoin/notes.txt").write_text("x")
    mask = installed.at("etc/systemd/system/wangcoin-old.service")
    mask.symlink_to("/dev/null")
    assert check(installed) == [
        f"not in the repository: /{file}"
        for file in (
            "etc/systemd/system/wangcoin-old.service",
            "opt/wangcoin/notes.txt",
        )
    ]


@pytest.mark.parametrize("name", ["old", "lib/old"])
def test_a_link_goes_but_nothing_behind_it(installed, tmp_path, name):
    (tmp_path / "elsewhere/deep").mkdir(parents=True)
    files = [tmp_path / f"elsewhere/{file}" for file in ("a", "deep/b", ".c.new")]
    for file in files:
        file.touch()
    link = installed.at(f"opt/wangcoin/{name}")
    link.symlink_to(tmp_path / "elsewhere")
    assert check(installed) == [f"not in the repository: /opt/wangcoin/{name}"]
    installed.installer().update()
    assert not link.is_symlink() and all(file.exists() for file in files)


def test_what_a_link_in_place_of_our_folder_leads_to_is_not_looked_through(
    installed, tmp_path
):
    opt, elsewhere = installed.at("opt/wangcoin"), tmp_path / "elsewhere"
    opt.rename(elsewhere)
    opt.symlink_to(elsewhere)
    (elsewhere / "private").touch()
    before = names(elsewhere)
    assert check(installed) == ["/opt/wangcoin is a link"]
    refuses(installed.installer().update, "is not a folder")
    assert names(elsewhere) == before and opt.is_symlink()


def test_a_drop_in_folder_that_is_a_link_is_refused(installed, tmp_path):
    folder = installed.at("etc/systemd/system/wangcoin-miner@.service.d")
    shutil.move(folder, tmp_path / "elsewhere")
    folder.symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere/.other.new").touch()
    refuses(installed.installer().update, "is not a folder")
    assert names(tmp_path / "elsewhere") == ".other.new endpoints.conf"


def test_a_power_cut_during_an_installation_or_update(site):
    """The mark goes only once all is on the disk; before it is there, nothing goes."""
    seen = []

    def files() -> int:
        """How many are installed."""
        there = [path for path in site.root.rglob("*") if path.is_file()]
        return len([path for path in there if "wangcoin.staging" not in str(path)])

    def look():
        marks = [site.state / name for name in ("untried", "updating")]
        miners = [site.at(f"opt/wangcoin/miners/miner-1.0{x}") for x in (".sha256", "")]
        there = [[path.exists() for path in paths] for paths in (marks, miners)]
        seen.append((*there, files()))

    site.on_sync = look
    site.installer().install()
    assert seen[1:] == [([True, False], [False, False], files() + 1)]
    seen.clear()

    site.real_profile("a")
    site.gpu("0000:4e:00", uuid("e"), 4)
    old = files()
    site.installer().update()
    mark, none = [False, True], [False, False]
    # A miner only after its .sha256: `update` could not mend an empty one.
    [_, *first, (*before, _), last] = seen
    assert first == [(mark, none, old + 1)] and before == [mark, [True, False]]
    assert last == (mark, [True, True], files() + 1)
    places = ("opt", "etc/systemd/system", "usr/local/bin", "var/lib")
    places = ["sync", "-f", *(str(site.at(place)) for place in places)]
    assert site.called("sync")[3:] == [places] * 3


def test_update_before_install(site):
    before = site.tree()
    refuses(site.installer().update, "not installed")
    assert site.tree() == before


def test_update_adds_a_new_card_last(grown):
    seen = []
    users = grown.at("opt/wangcoin.staging/sysusers.conf")

    def look():
        seen.append(grown.at("var/lib/wangcoin/cards/4").exists())
        seen.append("\nu wangcoin-m4 " in users.read_text())
        # Without this folder gpu-yield would refuse a job on the card.
        assert "var/lib/wangcoin/holds/4" in grown.owners

    grown.on_reload = look
    old = grown.tree()
    grown.installer().update()
    assert seen == [False, True]
    assert len(grown.called("systemd-sysusers", str(users))) == 1
    assert mode_of(grown.at("var/lib/wangcoin/cards/4")) == 0o644
    assert grown.at("var/lib/wangcoin/holds/4").is_dir()
    assert grown.owners["var/lib/wangcoin/holds/4"] == ("daemon", None)
    card = "var/lib/wangcoin/cards/2"
    assert grown.tree()[card] == old[card]


@pytest.mark.parametrize("lock", LOCKS)
def test_no_new_card_while_a_lock_is_held(grown, lock):
    before = grown.tree()
    with held(grown, lock):
        refuses(grown.installer().update, str(grown.locks[lock]))
    assert grown.tree() == before


@pytest.mark.parametrize("name", IN_USE)
def test_no_new_card_while_in_use(grown, name):
    use, why = IN_USE[name]
    use(grown)
    before = grown.tree()
    refuses(grown.installer().update, why)
    assert grown.tree() == before


def test_a_card_that_is_gone_keeps_its_file(installed):
    [slot] = [slot for slot, (_, minor) in GPUS.items() if minor == 2]
    shutil.rmtree(installed.paths.gpus / f"{slot}.0")
    installed.installer().update()
    assert installed.at("var/lib/wangcoin/cards/2").exists()


def test_update_keeps_an_installed_miner(site):
    site.real_profile()
    site.installer().install()
    miner = site.at("opt/wangcoin/miners/miner-1.0/kit/miner")
    inode = miner.stat().st_ino
    (site.local / "miners/miner.tar.xz").unlink()
    site.installer().update()  # needs no archive
    assert miner.stat().st_ino == inode
    archive = site.archive(GOOD[0], GOOD[1], name="again.tar.gz")
    site.real_profile(file=archive)
    refused_and_unchanged(site, site.installer().update, "miner-1.0")
    site.save_host(profiles=["fake"])
    site.installer().update()
    assert names(site.at("opt/wangcoin/miners")) == ""


def test_a_dropped_miner_loses_its_hash_first(site, monkeypatch):
    """If `update` is killed in between, the rest of the miner is not trusted."""
    site.real_profile()
    site.installer().install()
    gone, remove = [], install.remove
    monkeypatch.setattr(install, "remove", lambda x: (gone.append(x.name), remove(x)))
    site.save_host(profiles=["fake"])
    site.installer().update()
    assert [name for name in gone if name.startswith("miner-")] == [
        "miner-1.0.sha256",
        "miner-1.0",
    ]


def test_a_miner_folder_without_its_hash_is_not_trusted(site):
    site.real_profile()
    site.installer().install()
    site.at("opt/wangcoin/miners/miner-1.0.sha256").unlink()
    refused_and_unchanged(site, site.installer().update, "miner-1.0")


# --- uninstall


def kept(site) -> list[str]:
    return sorted(
        str(path.relative_to(site.root))
        for path in site.root.rglob("*wangcoin*")
        if path.relative_to(site.root).parts[0] != "sys"
    )


def test_uninstall(site):
    site.real_profile()
    site.installer().install()
    state = site.state
    (state / "enabled").touch()
    (state / "live-test").touch()
    (state / "state/hours.jsonl").write_text("x")
    (state / "money/payouts.csv").write_text("y")
    site.at("run/wangcoin-fwd").mkdir()
    site.at("usr/local/bin/wangcoin-other").symlink_to("/usr/bin/true")  # not ours
    site.calls.clear()
    site.miner(True)
    seen = []

    def stop():
        seen.append((state / "enabled").exists())
        site.miner(False)

    site.on_stop = stop
    site.jobs = ["12 wangcoin-miner start waiting\n", ""]
    site.installer().uninstall()
    assert seen == [False]  # switched off before anything was stopped
    assert names(site.kept) == "money state"
    assert (site.kept / "state/hours.jsonl").read_text() == "x"
    assert (site.kept / "money/payouts.csv").read_text() == "y"
    assert kept(site) == ["usr/local/bin/wangcoin-other", KEPT]
    states = "--state=active,activating,deactivating,reloading"
    look = [
        f"systemctl --no-legend --plain list-units {states} wangcoin*",
        "systemctl --no-legend --plain list-jobs wangcoin*",
    ]
    assert [" ".join(call) for call in site.calls] == [
        "systemctl disable wangcoin-market.timer wangcoin.service",
        "systemctl stop wangcoin*",
        *look,
        *look,
        f"fuser {' '.join(str(x) for x in sorted(site.at('dev').iterdir()))}",
        "systemctl reset-failed wangcoin*",
        f"systemctl stop {JOURNALS}",
        "systemctl daemon-reload",
    ]
    refuses(site.installer().uninstall, "not installed")
    assert check(site) == ["not installed"]
    before = site.tree()
    site.job = subprocess.CompletedProcess([], 76, "", "refused")
    refuses(site.installer().install, "refused")
    assert site.tree() == before
    site.job = subprocess.CompletedProcess([], 0, "", "")
    site.installer().install()  # and back again
    assert (state / "state/hours.jsonl").read_text() == "x"
    assert (state / "money/payouts.csv").read_text() == "y"
    assert not site.kept.exists()


def test_uninstall_leaves_no_empty_folders(installed):
    installed.installer().uninstall()
    assert kept(installed) == []


@pytest.mark.parametrize("action", ["uninstall", "undo"])
def test_the_locks_are_held_until_the_end(site, monkeypatch, action):
    """The sampler's too, and all from before the first look at the GPUs. The same goes
    for undoing an installation beside which no GPU job runs."""
    seen, remove = [], install.remove
    if action == "uninstall":
        site.installer().install()

    def begin():
        sampler = os.open(site.state / "sampler", os.O_RDONLY)
        locks = [*site.locks.values(), f"/proc/self/fd/{sampler}"]

        def look(_=None):
            assert not any(map(cards.lock_is_free, locks))
            seen.append(site.state.exists())

        monkeypatch.setattr(install, "remove", lambda x: (look(), remove(x), look()))
        site.on_fuser = look
        return locks

    if action == "uninstall":
        locks = begin()
        site.installer().uninstall()
        assert seen.pop(0)
    else:
        locks = []
        site.job, site.on_job = REFUSED, lambda: locks.extend(begin())
        refuses(site.installer().install, "refused: why")
    assert seen and not any(seen)  # the folder goes before anything else
    assert all(map(cards.lock_is_free, locks))


def test_no_job_has_a_card_when_the_folder_goes(installed, monkeypatch):
    seen, rename = [], Path.rename

    def renamed(old, new):
        if old == installed.state:
            files = sorted((old / "cards").iterdir())
            seen.extend(cards.lock_is_free(file) for file in files)
        rename(old, new)

    monkeypatch.setattr(Path, "rename", renamed)
    installed.installer().uninstall()
    assert seen == [False] * 4


def test_uninstall_loses_no_records(installed):
    """Should there ever be both folders, neither replaces the other."""
    installed.kept.mkdir()
    for folder in (installed.kept, installed.state):
        (folder / "money/x").parent.mkdir(exist_ok=True)
        (folder / "money/x").write_text(folder.name)
    refuses(installed.installer().uninstall, "not empty", "still installed")
    for folder in (installed.kept, installed.state):
        assert (folder / "money/x").read_text() == folder.name


def test_uninstall_waits_for_the_miners(installed, monkeypatch):
    installed.miner(True)
    monkeypatch.setattr(time, "sleep", lambda _: installed.miner(False))
    installed.installer().uninstall()


def test_uninstall_does_not_wait_forever(installed, monkeypatch):
    monkeypatch.setattr(install, "STOP_LIMIT", 0.6)
    installed.miner(True)
    before = installed.tree()
    refuses(installed.installer().uninstall, "wangcoin.slice", "Mining is switched off")
    assert installed.tree() == before


def test_uninstall_waits_for_a_queued_start(installed, monkeypatch):
    monkeypatch.setattr(install, "STOP_LIMIT", 0.6)
    installed.jobs = ["12 wangcoin-miner start waiting\n"] * 20
    refuses(installed.installer().uninstall, "12 wangcoin-miner start waiting")
    assert installed.at("var/lib/wangcoin/cards/2").exists()


def test_uninstall_waits_for_a_unit_that_stays_active(installed, monkeypatch):
    monkeypatch.setattr(install, "STOP_LIMIT", 0.1)
    installed.units = "wangcoin-market.timer loaded active waiting x\n"
    refuses(installed.installer().uninstall, "wangcoin-market.timer")
    assert installed.at("var/lib/wangcoin/cards/2").exists()


@pytest.mark.parametrize("name", IN_USE)
def test_uninstall_refuses_while_in_use(installed, name):
    use, why = IN_USE[name]
    use(installed)
    before = installed.tree()
    installed.at("var/lib/wangcoin/enabled").touch()
    if "package" in name:  # nothing is stopped either
        before = installed.tree()
        refuses(installed.installer().uninstall, why)
        assert installed.calls == []
    else:
        refuses(installed.installer().uninstall, why, "Mining is switched off")
    assert installed.tree() == before


def test_uninstall_looks_for_packages_again(installed):
    """Stopping everything may have taken a while."""
    use, why = dpkg_holds("lock")
    before = installed.tree()
    installed.on_stop = lambda: use(installed)
    refuses(installed.installer().uninstall, why, "Mining is switched off")
    before["proc/locks"] = installed.tree()["proc/locks"]
    assert installed.tree() == before


@pytest.mark.parametrize("lock", LOCKS)
def test_uninstall_refuses_while_a_lock_is_held(installed, lock):
    before = installed.tree()
    with held(installed, lock):
        refuses(installed.installer().uninstall, str(installed.locks[lock]))
    assert installed.tree() == before


@pytest.fixture
def stays(installed, monkeypatch):
    """The folder must not be moved, not even for a moment."""
    rename = Path.rename

    def renamed(old, new):
        assert old != installed.state
        rename(old, new)

    monkeypatch.setattr(Path, "rename", renamed)
    yield
    whole(installed, installed.state)


@pytest.mark.usefixtures("stays")
def test_uninstall_refuses_while_a_card_is_held(installed):
    before = installed.tree()
    with installed.locked(installed.state / "cards/2", shared=True):
        refuses(installed.installer().uninstall, "cards/2", "Mining is switched off")
    assert installed.tree() == before


def test_uninstall_waits_for_a_card(installed, monkeypatch):
    monkeypatch.setattr(install, "CARDS_LIMIT", 5)
    argv = ["flock", "-s", installed.state / "cards/2", "sh", "-c", "echo; sleep 0.5"]
    with subprocess.Popen(argv, stdout=subprocess.PIPE) as job:
        job.stdout.readline()
        installed.installer().uninstall()


def test_uninstall_refuses_while_somebody_samples(installed):
    """By hand; the lock file must not be replaced under a running sampler."""
    before = installed.tree()
    sampler = installed.at("var/lib/wangcoin/sampler")
    with installed.locked(sampler):
        refuses(installed.installer().uninstall, str(sampler), "Mining is switched off")
    assert installed.tree() == before


def on_card(monkeypatch, card: int, action):
    """Runs `action` once, when the installer first tries this card's lock. It has the
    host's locks and those of the cards before this one by then."""
    lock, done = install.lock, []

    def first(file):
        if str(getattr(file, "name", "")).endswith(f"/cards/{card}") and not done:
            done.append(file)
            action()
        return lock(file)

    monkeypatch.setattr(install, "lock", first)


@pytest.mark.usefixtures("stays")
def test_a_registration_made_at_the_last_moment(installed, monkeypatch):
    """By a job that came after the first look and has lost its lock already."""
    on_card(monkeypatch, 1, lambda: installed.hold(1, kind="sticky", target="x"))
    refuses(installed.installer().uninstall, "card 1")


def test_a_registration_that_is_about_to_end(installed, monkeypatch):
    """A job has just let go of its card's lock; its last process is still ending."""
    job = "/system.slice/x.scope"

    def late():
        installed.cgroup(job, True)
        installed.hold(1, target=job)
        monkeypatch.setattr(time, "sleep", lambda _: installed.cgroup(job, False))

    on_card(monkeypatch, 1, late)
    installed.installer().uninstall()
    assert kept(installed) == []


@pytest.mark.usefixtures("stays")
def test_mining_switched_on_at_the_last_moment(installed, monkeypatch):
    on_card(monkeypatch, 1, (installed.state / "enabled").touch)
    refuses(installed.installer().uninstall, "wangcoin-stop")


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_after_a_killed_uninstall(installed, monkeypatch, action):
    """Whichever comes next goes on, unless somebody still has a card's lock."""
    (installed.state / "money/payouts.csv").write_text("y")
    installed.state.rename(installed.kept)
    (installed.kept / "enabled").touch()  # wangcoin-start at that very moment
    installed.at("etc/systemd/system/wangcoin.service").unlink()
    refuses(installed.installer().update, "not installed")
    act = getattr(installed.installer(), action)
    job = "/user.slice/gpu-yield-7-ab.scope"
    installed.cgroup(job, True)
    before = installed.tree()
    with installed.locked(installed.kept / "cards/2", shared=True):
        refuses(act, "cards/2")
    with installed.locked(installed.kept / "sampler"):
        refuses(act, "sampler")
    hold = installed.hold(1, target=job)
    refuses(act, "card 1")
    hold.unlink()
    # maybe the only sign of a job whose launchers were killed
    hold = installed.hold(1, kind="sticky", target="no-scope-7-ab")
    refuses(act, "card 1", f"delete {hold}")
    hold.unlink()
    installed.hold(2, kind="sticky", target="wolf")  # nobody can release it any more
    del before[f"{KEPT}/enabled"]
    del before[f"{KEPT}/holds/2"]
    now = installed.tree()
    assert {x: y for x, y in now.items() if f"{KEPT}/holds/2" not in x} == before
    act()
    if action == "install":
        assert (installed.state / "money/payouts.csv").read_text() == "y"
        assert check(installed) == []
        installed.installer().uninstall()
    assert kept(installed) == [KEPT] and names(installed.kept) == "money state"


def test_an_uninstallation_killed_at_its_very_end(installed):
    """Only empty folders are left, and maybe half a list of the profiles' miners."""
    installed.installer().uninstall()
    (installed.kept / "money").mkdir(parents=True)
    installed.kept.joinpath("state").mkdir()
    (installed.kept / "state/.profiles.json.new").write_text("{")
    refuses(installed.installer().uninstall, "not installed")
    assert kept(installed) == []
    (installed.kept / "money").mkdir(parents=True)
    (installed.kept / "money/payouts.csv").write_text("y")
    refuses(installed.installer().uninstall, "not installed")
    assert (installed.kept / "money/payouts.csv").exists()


def test_the_installed_host_file_goes_last(installed, monkeypatch):
    """A next `uninstall` may have nothing else to go by."""
    gone, real = [], install.remove
    monkeypatch.setattr(install, "remove", lambda path: (gone.append(path), real(path)))
    installed.installer().uninstall()
    assert gone[-2:] == [installed.kept, installed.at("etc/wangcoin")]
    assert kept(installed) == []


def test_check_names_what_a_killed_run_has_left(installed):
    (installed.at("opt/wangcoin.staging") / "miners").mkdir(parents=True)
    said = "left by a run that was killed: /opt/wangcoin.staging"
    assert check(installed) == [said]
    installed.installer().update()
    assert check(installed) == []


@pytest.mark.parametrize("folder", ["money", "holds/0", "cards"])
def test_check_when_a_file_has_taken_the_place_of_a_folder(installed, folder):
    path = installed.state / folder
    shutil.rmtree(path)
    path.touch()
    installer = installed.installer()
    installer.real = True  # it looks at the owners, too
    assert any(folder in line for line in installer.check())


def test_a_miner_that_a_killed_uninstall_has_left(site):
    """It goes, so its program is not there for a profile that means another archive."""
    site.real_profile()
    site.installer().install()
    site.state.rename(site.kept)
    other = site.archive(entry("kit/other", mode=0o755), name="other.tar.gz")
    site.real_profile(file=other)
    before = site.tree()
    refuses(site.installer().install, "there is no program")
    assert site.tree() == before
    site.real_profile("another", file=other, argv=[f"{MINER}/kit/other"])
    site.installer().install()
    assert names(site.at("opt/wangcoin/miners/miner-1.0/kit")) == "other"


def test_uninstall_when_nothing_else_is_left(installed):
    for path in installed.installer().ours():
        install.remove(path)
    assert "missing: /opt/wangcoin" in check(installed)
    installed.installer().uninstall()
    assert not installed.state.exists()


# --- with the real gpu-yield


@pytest.fixture
def gpu_yield(site, tmp_path) -> dict:
    """The environment in which the real gpu-yield sees only temporary files."""
    if not GPU_YIELD.exists():
        pytest.skip("gpu-yield is not part of the public repository")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("busctl", "logger", "sudo", "systemctl", "systemd-run"):
        site.program(stubs / name)
    own = "/system.slice/llama-server.service"  # a cgroup that gpu-yield keeps
    site.cgroup(own, True)
    (tmp_path / "self").write_text(f"0::{own}\n")
    paths = {
        "STATE": site.state,
        "CGROUP": site.paths.cgroup,
        "GPUS": site.paths.gpus,
        "SELF": tmp_path / "self",
        "TRANSIENT": tmp_path,
        "ADMISSION": site.locks["admission"],
        "ALERT": tmp_path / "no-alert",
    }
    env = {f"GPU_YIELD_{name}": str(path) for name, path in paths.items()}
    env |= {"GPU_YIELD_TEST": "1", "PATH": f"{stubs}:/usr/bin:/bin"}
    # Should it take one more variable, or ignore one, it would use the host's own files
    # and locks. So look first; this only defines its functions.
    hooks = re.findall(r'HOOK\("GPU_YIELD_(\w+)"', GPU_YIELD.read_text())
    assert sorted(hooks) == sorted(paths)
    show = f"import runpy; g = runpy.run_path({str(GPU_YIELD)!r}); "
    show += f"print(*(g[name] for name in {tuple(paths)}), sep='\\n')"
    argv = [sys.executable, "-c", show]
    done = subprocess.run(argv, check=True, env=env, capture_output=True, text=True)
    assert done.stdout.splitlines() == [str(path) for path in paths.values()]
    return env


@pytest.fixture
def job(installed, gpu_yield, tmp_path):
    """Starts a job through the real gpu-yield; it notes what it sees at its start."""
    env = gpu_yield | {"CUDA_VISIBLE_DEVICES": uuid("a")}  # card 2
    seen = tmp_path / "seen"
    started = []

    class Job:
        def start(self):
            look = f"ls -d {installed.state}* {installed.state}/cards"
            script = f"{look} >{seen}.new 2>&-; mv {seen}.new {seen}; exec sleep 30"
            started.append(
                subprocess.Popen(
                    [GPU_YIELD, "--", "sh", "-c", script],
                    env=env,
                    start_new_session=True,
                )
            )
            # It is on its way: it waits for its card's lock.
            wait_for(lambda: str(installed.state / "cards/2") in self.links())
            assert not seen.exists()

        def links(self) -> list[str]:
            found = []
            for path in Path(f"/proc/{started[0].pid}/fd").iterdir():
                with contextlib.suppress(OSError):
                    found.append(os.readlink(path))
            return found

        def saw(self) -> list[str]:
            wait_for(seen.exists)
            return [Path(line).name for line in seen.read_text().splitlines()]

    yield Job()
    for process in started:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def wait_for(condition):
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_a_job_that_starts_before_a_refusal(installed, job, monkeypatch):
    """`uninstall` has locked its card already, but does not get the next one."""
    monkeypatch.setattr(install, "CARDS_LIMIT", 1)
    on_card(monkeypatch, 3, job.start)
    with installed.locked(installed.state / "cards/3", shared=True):
        refuses(installed.installer().uninstall, "cards/3")
    assert sorted(job.saw()) == ["cards", "wangcoin"]
    assert not cards.lock_is_free(installed.state / "cards/2")
    [hold] = cards.holds(installed.paths, "2")
    assert cards.counts(installed.paths, hold)
    refuses(installed.installer().uninstall, "card 2")


def test_a_job_that_starts_before_a_removal_ends(installed, job, monkeypatch):
    (installed.state / "money/payouts.csv").write_text("y")
    on_card(monkeypatch, 3, job.start)
    removed, here = install.remove, installed.locks["admission"]

    def remove(path):  # by then it waits for the admission lock
        wait_for(lambda: str(here) in job.links())
        removed(path)

    monkeypatch.setattr(install, "remove", remove)
    installed.installer().uninstall()
    assert job.saw() == ["wangcoin.kept"]
    # It runs without a card, but it keeps the next installation away.
    refuses(installed.installer().install, str(here))


# --- the host's own gpu-job, tried once the locks are free again


def test_a_gpu_job_is_tried_as_the_user(site):
    site.installer().install()
    how = "--quiet --wait --pipe --collect --service-type=exec --unit=wangcoin-try"
    how += " --uid=daemon --property=RuntimeMaxSec=30 --property=KillSignal=SIGKILL"
    job = ["systemd-run", *how.split(" "), str(site.gpu_job), "true"]
    assert site.called("systemd-run") == [job]


@pytest.fixture
def through_gpu_yield(site, gpu_yield, monkeypatch):
    """gpu-job takes its lock and starts the real gpu-yield, as the host's own does."""
    env = " ".join(f"{name}='{value}'" for name, value in gpu_yield.items())
    command = f"exec env -i {env} flock -s {site.locks['maintenance']} {GPU_YIELD}"
    site.program(site.gpu_job, f'{command} --cards all --wait 1 -- "$@"\n')
    really_try(site, monkeypatch)


def really_try(site, monkeypatch):
    """Runs the stand-in for gpu-job, though not in a service or as another user."""

    def run(*argv, **more):
        if argv[0] == "/usr/bin/systemd-run":
            limit = re.search("RuntimeMaxSec=([0-9.]+)", " ".join(map(str, argv)))[1]
            return REAL_RUN("timeout", "-s", "KILL", limit, *argv[-2:], **more)
        return (REAL_RUN if argv[0] == site.gpu_job else site.run)(*argv, **more)

    monkeypatch.setattr(install, "run", run)


@pytest.mark.usefixtures("through_gpu_yield")
def test_a_job_through_the_real_gpu_yield(site):
    site.installer().install()
    for card in "0123":  # it has been there
        assert [x.kind for x in cards.holds(site.paths, card)] == ["cgroup"]
    whole(site, site.state)


@pytest.mark.usefixtures("through_gpu_yield")
def test_a_job_that_the_real_gpu_yield_refuses(site):
    """Because the folder is not as it needs it."""
    before = site.tree()

    def break_it():
        site.on_reload = lambda: None
        (site.kept / "holds/2").rmdir()

    site.on_reload = break_it
    refuses(site.installer().install, "ended with 76", "card 2: cannot register")
    assert site.tree() == before
    assert all(map(cards.lock_is_free, site.locks.values()))


@pytest.mark.parametrize("real", [True, False])
def test_a_job_that_hangs(site, monkeypatch, real):
    """It is ended with everything that it has started, or its lock would stay."""
    monkeypatch.setattr(install, "JOB_LIMIT", 0.5)
    lock = site.locks["maintenance"]
    site.program(site.gpu_job, f"# gpu-yield\nexec flock -s {lock} sleep 30\n")
    really_try(site, monkeypatch)
    before = site.tree()
    begin = time.monotonic()
    installer = install.Installer(site.repo, site.local, site.root, real)
    refuses(installer.install, f"{site.gpu_job}", "timed out after 0.5 seconds")
    assert time.monotonic() - begin < 5
    assert site.tree() == before and cards.lock_is_free(lock)


def test_killed_during_the_try(site, monkeypatch):
    """The job ends all the same, and the installation does not count as finished."""
    monkeypatch.setattr(install, "JOB_LIMIT", 1)
    lock, here = site.locks["maintenance"], site.root.parent / "here"
    hangs = f"# gpu-yield\nexec flock -s {lock} sh -c 'touch {here}; sleep 30'\n"
    site.program(site.gpu_job, hangs)
    really_try(site, monkeypatch)
    if not (child := os.fork()):
        try:
            site.installer().install()
        finally:
            os._exit(0)
    wait_for(here.exists)
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    whole(site, site.state)
    assert not cards.lock_is_free(lock)
    wait_for(lambda: cards.lock_is_free(lock))
    unfinished = "/var/lib/wangcoin/untried"
    assert check(site) == [f"unfinished, run install again: {unfinished}"]
    refuses(site.installer().update, "unfinished", "run install again")
    refuses(site.installer().install, "no GPU job")  # tries it again, and undoes it all
    assert kept(site) == []


@pytest.mark.parametrize("name", IN_USE)
def test_an_unfinished_installation_stays_while_in_use(installed, name):
    """What refuses a new one also refuses to replace this one."""
    use, why = IN_USE[name]
    installed.at("var/lib/wangcoin/untried").touch()
    use(installed)
    before = installed.tree()
    refuses(installed.installer().install, why)
    assert installed.tree() == before


@pytest.mark.usefixtures("stays")
@pytest.mark.parametrize("why", ["enabled", "running"])
def test_an_unfinished_installation_stays_while_mining(installed, why):
    installed.at("var/lib/wangcoin/untried").touch()
    if why == "enabled":
        installed.at("var/lib/wangcoin/enabled").touch()
    else:
        installed.miner(True)
    refuses(installed.installer().install, "wangcoin")
    assert (installed.state / "untried").exists()


def test_an_interrupt_during_the_try(site):
    before = site.tree()

    def interrupt():
        raise KeyboardInterrupt

    site.on_job = interrupt
    with pytest.raises(KeyboardInterrupt):
        site.installer().install()
    assert site.tree() == before


REFUSED = subprocess.CompletedProcess([], 76, "", "gpu-yield: refused: why\n")


def test_undoing_waits_for_the_locks(site):
    """Other jobs that wait for gpu-yield hold them, but not for long."""
    before, others = site.tree(), []

    def job():
        flock = ["flock", "-s", site.locks["maintenance"], "sh", "-c"]
        flock += ["echo; sleep 0.7"]
        others.append(subprocess.Popen(flock, stdout=subprocess.PIPE))
        others[0].stdout.readline()

    site.on_job, site.job = job, REFUSED
    why = "ended with 76: gpu-yield: refused: why"
    refuses(site.installer().install, "no GPU job", str(site.gpu_job), why)
    assert others[0].wait() == 0
    others[0].stdout.close()
    assert site.tree() == before


HALF = ["half removed: run install or uninstall"]


@pytest.fixture
def others(site, monkeypatch):
    """From the trial job on, somebody holds a lock that undoing it needs."""
    monkeypatch.setattr(install, "UNDO_LIMIT", 0.3)
    lock = site.locks["maintenance"]
    with contextlib.ExitStack() as held:
        site.on_job = lambda: held.enter_context(site.locked(lock, shared=True))
        yield held


@pytest.mark.parametrize("then", ["install", "uninstall"])
def test_undoing_does_not_wait_forever(site, others, then):
    """Without the locks it only moves the folder away, so that GPU jobs run again."""
    site.job, lock = REFUSED, str(site.locks["maintenance"])
    why = ["refused: why", "GPU jobs run as before", lock, "run uninstall"]
    refuses(site.installer().install, *why)
    assert not site.state.exists() and (site.kept / "untried").exists()
    assert check(site) == HALF
    refuses(site.installer().update, "not installed")
    refuses(site.installer().uninstall, lock)
    others.close()
    site.job, site.on_job = subprocess.CompletedProcess([], 0, "", ""), lambda: None
    getattr(site.installer(), then)()
    assert check(site) == ([] if then == "install" else ["not installed"])


@pytest.mark.usefixtures("through_gpu_yield")
def test_gpu_jobs_run_after_an_undo_without_the_locks(site, monkeypatch):
    """The real gpu-yield, which cannot register a job here."""
    monkeypatch.setattr(install, "UNDO_LIMIT", 0.3)
    site.on_reload = lambda: (site.kept / "holds/2").chmod(0o555)
    tries = install.Installer.try_a_job
    with contextlib.ExitStack() as others:

        def trying(installer):
            others.enter_context(held(site, "transcription"))
            tries(installer)

        monkeypatch.setattr(install.Installer, "try_a_job", trying)
        refuses(site.installer().install, "card 2: cannot register", "run uninstall")
        assert REAL_RUN(site.gpu_job, "true").returncode == 0


@pytest.mark.parametrize("why", ["enabled", "miner"])
def test_no_folder_is_moved_from_under_a_miner(site, others, why):
    """Nobody can start one in an untried installation. But if one is there, GPU jobs
    have to find it."""
    job, site.job = site.on_job, REFUSED

    def started():
        job()
        (site.state / "enabled").touch() if why == "enabled" else site.miner(True)

    site.on_job = started
    command = f"'wangcoin-stop && mv -T {site.state} {site.kept}'"
    command = f"sudo flock -n {site.at('opt')} sh -c {command}"  # as wangcoin-start
    refuses(site.installer().install, "refused: why", "undone", command)
    whole(site, site.state)


def test_an_interrupt_while_undoing_waits(site, others, monkeypatch):
    """It takes a while and says nothing, so somebody may well press Ctrl-C."""

    def interrupt(_):
        raise KeyboardInterrupt

    site.job = REFUSED
    monkeypatch.setattr(time, "sleep", interrupt)
    why = ["refused: why", "KeyboardInterrupt", "GPU jobs run as before"]
    refuses(site.installer().install, *why)
    assert not site.state.exists()


@pytest.mark.parametrize("name", IN_USE)
def test_uninstall_moves_an_untried_installation_away(installed, name):
    """It is of an `install` that was killed, and maybe no GPU job runs beside it."""
    (installed.state / "untried").touch()
    use, why = IN_USE[name]
    use(installed)
    refuses(installed.installer().uninstall, why, "GPU jobs run as before")
    assert check(installed) == HALF


def test_uninstall_without_the_locks_can_be_repeated(installed):
    (installed.state / "untried").touch()
    with held(installed, "run"):
        lock = str(installed.locks["run"])
        refuses(installed.installer().uninstall, lock, "GPU jobs run as before")
    installed.installer().uninstall()
    assert kept(installed) == []


# --- stopped after each step


def changes(root: Path, event: str, args: tuple) -> bool:
    """Whether this audit event is a change below the root."""
    if event == "open":
        writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT
        if not isinstance(args[2], int) or not args[2] & writes:
            return False
    elif event not in {
        f"os.{name}"
        for name in ("mkdir", "rename", "remove", "rmdir", "chmod", "symlink")
    }:
        return False
    # os.symlink has the link second; a name without a folder is one of shutil.rmtree.
    path = str(args[event == "os.symlink"])
    return not path.startswith("/") or path.startswith(f"{root}/")


def stopped(site, action: str, step: int, killed: bool) -> bool:
    """Runs the action in a process that ends just before its change number `step`:
    killed at once, or with an exception. False if there were not so many. "undo" is an
    `install` after which no GPU job runs, from there on."""
    if not (child := os.fork()):
        count, on = itertools.count(1), [action != "undo"]

        def hook(event, args):
            if on[0] and changes(site.root, event, args) and next(count) == step:
                if killed:
                    os.kill(os.getpid(), signal.SIGKILL)
                raise KeyboardInterrupt

        if action == "undo":
            site.on_job, site.job = lambda: on.insert(0, True), REFUSED
        code = 1
        try:
            sys.addaudithook(hook)
            getattr(site.installer(), action.replace("undo", "install"))()
            code = 0
        except install.Refused:
            code = 0 if action == "undo" else 1
        except KeyboardInterrupt:
            code = 2
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    assert code in (0, -signal.SIGKILL if killed else 2)
    return code != 0


@pytest.fixture
def quick(site, monkeypatch):
    """Without the compiler. The records have something in them."""
    run = site.run

    def quickly(*argv, **more):
        if "gcc" in argv[0]:
            shutil.copy("/usr/bin/true", argv[argv.index("-o") + 1])
            return subprocess.CompletedProcess(argv, 0, "", "")
        return run(*argv, **more)

    monkeypatch.setattr(install, "run", quickly)
    site.real_profile()
    site.installer().install()
    (site.state / "money/payouts.csv").write_text("y")
    (site.state / "state/hours.jsonl").write_text("x")
    site.installer().uninstall()
    return site


def records(site):
    """They are in one of the two places, and the other one does not exist."""
    [state] = [path for path in (site.state, site.kept) if path.exists()]
    assert (state / "money/payouts.csv").read_text() == "y"
    assert (state / "state/hours.jsonl").read_text() == "x"


STEPS = 60  # an installation makes at least so many changes, or undoes them


@pytest.mark.parametrize("then", ["install", "uninstall"])
@pytest.mark.parametrize("action", ["install", "uninstall", "undo"])
def test_killed_after_each_step(quick, action, then):
    """The folder is complete or does not exist, and any next run puts things right."""
    site, seen = quick, set()
    if action == "uninstall":
        site.installer().install()
    for step in itertools.count(1):
        going_on = stopped(site, action, step, killed=True)
        there = site.state.exists()
        seen.add(there)
        records(site)
        if there:
            whole(site, site.state)
            tried = action == "uninstall" or not going_on
            assert (site.state / "untried").exists() != tried
        if then == "install":
            if there and not (site.state / "untried").exists():
                refuses(site.installer().install, "already installed")
            else:
                site.installer().install()
            assert site.installer().check() == []
            whole(site, site.state)
        with contextlib.suppress(install.Refused):  # it may have been finished
            site.installer().uninstall()
        records(site)
        assert kept(site) == [KEPT] and names(site.kept) == "money state"
        if not going_on:
            break
        if action == "uninstall":
            site.installer().install()
    assert step > STEPS and seen == {True, False}


def test_an_interrupt_after_each_step_of_an_install(quick):
    """It undoes everything, also once the folder is in place."""
    before = quick.tree()
    for step in itertools.count(1):
        if not stopped(quick, "install", step, killed=False):
            break
        assert quick.tree() == before
    assert step > STEPS and quick.installer().check() == []


def test_an_interrupt_after_each_step_of_an_uninstall(quick):
    site = quick
    site.installer().install()
    for step in itertools.count(1):
        if not stopped(site, "uninstall", step, killed=False):
            break
        records(site)
        if site.state.exists():
            whole(site, site.state)
            assert site.installer().check() == []
        site.installer().uninstall()
        site.installer().install()
    assert step > STEPS and not site.state.exists()


def test_killed_after_each_step_of_an_update_with_a_new_card(quick):
    site = quick
    site.installer().install()
    site.gpu("0000:4e:00", uuid("e"), 4)
    for step in itertools.count(1):
        going_on = stopped(site, "update", step, killed=True)
        places = names(site.state / "holds").split()
        assert set(names(site.state / "cards").split()) <= set(places)
        records(site)
        site.installer().update()
        assert site.installer().check() == []
        whole(site, site.state)
        if not going_on:
            break
        for place in ("cards/4", "holds/4"):
            install.remove(site.state / place)
    assert step > STEPS


# --- check


def check(site) -> list[str]:
    before = site.tree(), dict(site.owners)
    lines = site.installer().check()
    assert (site.tree(), site.owners) == before
    return lines


def test_check(site):
    site.real_profile(argv=[f"{MINER}/kit/link"])
    assert check(site) == ["not installed"]
    site.installer().install()
    site.owners.clear()
    assert check(site) == []


@pytest.mark.parametrize(
    "path",
    [
        "var/lib/wangcoin/state/residue",
        "var/lib/wangcoin/holds/maintenance",
        "var/lib/wangcoin/holds/2",
        "var/lib/wangcoin/money",
        "var/lib/wangcoin/sampler",
        "var/lib/wangcoin/cards/2",
        "opt/wangcoin/bin/launch",
        "opt/wangcoin/etc/hosts",
        "etc/wangcoin/host.json",
        "etc/wangcoin/payout/coin.json",
        "etc/systemd/system/wangcoin.service",
        "etc/systemd/system/wangcoin-miner@.service.d/endpoints.conf",
        "usr/local/bin/wangcoin-stop",
    ],
)
def test_check_names_what_is_missing(site, path):
    site.real_profile()
    site.installer().install()
    site.owners.clear()
    install.remove(site.at(path))
    assert check(site) == [f"missing: /{path}"]


@pytest.mark.parametrize("name", ["bin/gputest", "miners/miner-1.0/kit/miner"])
def test_check_names_a_missing_program(site, name):
    site.real_profile()
    site.installer().install()
    site.owners.clear()
    site.at(f"opt/wangcoin/{name}").unlink()
    assert check(site) == [f"no program: /opt/wangcoin/{name}"]


def test_check_names_what_differs(site):
    site.real_profile()
    site.installer().install()
    site.owners.clear()
    site.at("opt/wangcoin/bin/launch").write_text("x")
    site.at("opt/wangcoin/lib/gputest.c").write_text("x")
    site.at("opt/wangcoin/lib/wangcoin/market.py").chmod(0o644)
    site.at("var/lib/wangcoin/state").chmod(0o700)
    site.at("opt/wangcoin/lib").chmod(0o700)
    site.at("var/lib/wangcoin/cards").chmod(0o700)
    site.at("opt/wangcoin/bin/gputest").chmod(0o700)
    site.at("opt/wangcoin/profiles/old").mkdir()
    site.at("opt/wangcoin/profiles/old/argv").touch()
    site.at("etc/systemd/system/wangcoin-fwd-old@.socket").touch()
    miners = site.at("opt/wangcoin/miners")
    (miners / "miner-1.0.sha256").write_text("0" * 64 + "\n")
    (miners / "miner-0.9").mkdir()
    (miners / "miner-1.0").chmod(0o700)
    residue = site.at("var/lib/wangcoin/state/residue")
    residue.rmdir()
    residue.touch(0o755)
    assert sorted(check(site)) == [
        "differs: /opt/wangcoin/bin/launch",
        "differs: /opt/wangcoin/lib",
        "differs: /opt/wangcoin/lib/gputest.c",
        "differs: /opt/wangcoin/lib/wangcoin/market.py",
        "differs: /opt/wangcoin/miners/miner-1.0",
        "differs: /opt/wangcoin/miners/miner-1.0.sha256",
        "differs: /var/lib/wangcoin/cards",
        "differs: /var/lib/wangcoin/state",
        "differs: /var/lib/wangcoin/state/residue",
        "no program: /opt/wangcoin/bin/gputest",
        "not in the repository: /etc/systemd/system/wangcoin-fwd-old@.socket",
        "not in the repository: /opt/wangcoin/miners/miner-0.9",
        "not in the repository: /opt/wangcoin/profiles/old/argv",
    ]


# --- the helpers that the tests above replace


def test_run(tmp_path):
    assert install.run("sh", "-c", "echo out; echo err >&2; exit 3").returncode == 3
    late = "(sleep 0.5; touch late) & wait"  # what it has started ends with it
    refuses(lambda: install.run("sh", "-c", f"cd {tmp_path}; {late}", limit=0.1), "sh")
    time.sleep(0.8)
    assert names(tmp_path) == ""
    refuses(lambda: install.run("sleep", 9, limit=0.1), "sleep")
    refuses(lambda: install.run("/nonexistent/program"), "/nonexistent/program")
    assert install.must("echo", "yes") == "yes\n"
    refuses(lambda: install.must("sh", "-c", "echo why >&2; exit 1"), "why")


def test_a_command_that_cannot_be_killed(monkeypatch):
    """The kernel does not end a process that waits in it for a disk or a driver."""
    killed, begin = [], time.monotonic()
    with monkeypatch.context() as patch:
        patch.setattr(os, "killpg", lambda pid, _: killed.append(pid))
        patch.setattr(install, "KILL_LIMIT", 0.2)
        refuses(lambda: install.run("sleep", 9, limit=0.1), "sleep", "cannot be ended")
    assert time.monotonic() - begin < 3
    os.killpg(killed[0], signal.SIGKILL)


def test_chown(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(os, "chown", lambda *args, **more: given.append((args, more)))
    user, group = pwd.getpwnam("games"), grp.getgrnam("daemon")
    install.chown(tmp_path, "games")
    install.chown(tmp_path, "root", "daemon")
    here = {"follow_symlinks": False}
    assert given == [
        ((tmp_path, user.pw_uid, user.pw_gid), here),
        ((tmp_path, 0, group.gr_gid), here),
    ]


# --- the command itself, with the real fuser and compiler


def command(site, *argv, **more):
    program = [sys.executable, "-I", site.repo / "src/install.py"]
    return subprocess.run(
        [*program, *argv],
        check=False,
        capture_output=True,
        text=True,
        umask=0o077,
        **more,
    )


def test_the_command(site):
    site.real_profile()
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    for action, said in (
        ("check", "not installed"),
        ("install", "installed, disabled"),
        ("check", "installed, disabled"),
        ("install", "already installed"),
        ("update", "installed, disabled"),
        ("uninstall", "sudo rm /etc/credstore/wangcoin-kraken"),
        ("uninstall", "not installed"),
    ):
        done = command(site, action, *where)
        refused = said in ("not installed", "already installed")
        assert done.returncode == 2 * refused, done
        assert said in done.stdout + done.stderr
        if action == "update":  # whatever the umask is
            assert mode_of(site.at("opt/wangcoin/bin/launch")) == 0o755
            assert mode_of(site.at("var/lib/wangcoin")) == 0o755
    # nothing new, as it would belong to root
    assert names(site.repo / "src/wangcoin/__pycache__") == "cards.cpython-312.pyc"


@pytest.mark.parametrize("text", [None, "{", "{}", "a wrong path"])
def test_uninstall_without_a_host_file_in_the_repository(site, text):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    assert command(site, "install", *where).returncode == 0
    file = site.local / "host.json"
    if text == "a wrong path":
        text = json.dumps(site.host | {"gpu_yield": "/"})
    file.unlink() if text is None else file.write_text(text)
    for action in ("update", "check", "install"):
        done = command(site, action, *where)
        assert done.returncode == 2 and "host.json" in done.stderr
    done = command(site, "uninstall", *where)
    assert done.returncode == 0 and "removed, except for" in done.stdout, done
    assert "/etc/wangcoin/host.json" in done.stderr
    assert kept(site) == []
    done = command(site, "uninstall", *where)  # and now there is none at all
    assert done.returncode == 2 and "host.json" in done.stderr
    assert "/etc/wangcoin" not in done.stderr


@pytest.mark.parametrize(
    "wrong",
    [{"gpu_yield": "/no/gpu-yield"}]
    + [{"install_locks": [x]} for x in ("/no/lock", "/no/gpu-admission.lock", "/tmp")]
    + [{"install_locks": ["/proc/gpu-admission.lock"]}]  # where none can be made
    + [{"install_locks": ["/etc/hostname/gpu-admission.lock"]}]
    + [{"claims": "/no/folder/claims"}, {"claims": "/etc/hostname"}],
    ids=str,
)
def test_uninstall_with_wrong_names_in_the_repository(site, wrong):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    assert command(site, "install", *where).returncode == 0
    right = site.host.copy()
    site.save_host(**wrong)
    etc = site.at("etc/wangcoin/host.json")
    etc.write_text(json.dumps(site.host))  # with both wrong, it switches mining off
    (site.state / "enabled").touch()
    done = command(site, "uninstall", *where)
    assert done.returncode == 2 and "Mining is switched off" in done.stderr
    etc.write_text(json.dumps(right))
    done = command(site, "uninstall", *where)
    assert done.returncode == 0 and "/etc/wangcoin/host.json" in done.stderr
    assert kept(site) == []


def test_uninstall_by_the_installed_host_file_makes_its_admission_lock(site):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    lock = site.locks["admission"].with_name("gpu-admission.lock")
    site.save_host(install_locks=[*site.host["install_locks"][:-1], str(lock)])
    assert command(site, "install", *where).returncode == 0
    lock.unlink()
    site.save_host(install_locks=["/no/lock"])
    done = command(site, "uninstall", *where)
    assert done.returncode == 0 and "/etc/wangcoin/host.json" in done.stderr
    assert lock.exists()


@pytest.mark.parametrize("what", ["miner-1.0", "miner-1.0.sha256"])
def test_an_installed_miner_that_is_a_link_is_not_trusted(site, tmp_path, what):
    site.real_profile()
    site.installer().install()
    there = site.at(f"opt/wangcoin/miners/{what}")
    there.rename(tmp_path / "moved")
    there.symlink_to(tmp_path / "moved")
    refuses(site.installer().update, "is a link")
    assert (tmp_path / "moved").exists()


def test_uninstall_makes_a_missing_admission_lock(site):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    lock = site.locks["admission"].with_name("gpu-admission.lock")
    site.save_host(install_locks=[*site.host["install_locks"][:-1], str(lock)])
    assert command(site, "install", *where).returncode == 0
    lock.unlink()
    done = command(site, "uninstall", *where)
    assert (done.returncode, done.stderr) == (0, "") and lock.exists()


def test_check_after_a_killed_uninstall(site):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    command(site, "install", *where)
    site.state.rename(site.kept)
    done = command(site, "check", *where)
    assert (done.returncode, done.stdout.splitlines()) == (2, HALF)


def test_the_command_sees_a_process_that_has_a_gpu_open(site):
    where = ("--local", site.local, "--root", site.root, "--no-systemd")
    with site.at("dev/nvidia0").open():
        done = command(site, "install", *where)
    assert done.returncode == 2 and str(os.getpid()) in done.stderr


def test_a_signal_leaves_nothing_behind(site, tmp_path):
    before = site.tree()
    slow = tmp_path / "slow.py"
    slow.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(site.repo / 'src')!r})\n"
        "import install\n"
        "def run(*argv, **more):\n"
        "    print('running', flush=True)\n"
        "    time.sleep(30)\n"
        "install.run = run\n"
        "sys.exit(install.main(sys.argv[1:]))\n"
    )
    argv = ["install", "--local", site.local, "--root", site.root, "--no-systemd"]
    with subprocess.Popen([sys.executable, slow, *argv], stdout=-1) as process:
        assert process.stdout.readline() == b"running\n"
        assert mode_of(site.at("opt/wangcoin.staging")) == 0o700
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 128 + signal.SIGTERM
    assert site.tree() == before


@pytest.fixture
def main(monkeypatch):
    """The command inside this process, on a real system that it must not touch."""

    def never(*_, **more):
        raise AssertionError("it went on")

    monkeypatch.setattr(install, "Installer", never)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def main(*argv) -> int:
        with pytest.raises(SystemExit) as ended:
            install.main([str(word) for word in argv])
        return ended.value.code

    return main


@pytest.mark.parametrize(
    "argv", [["--root", "x"], ["--no-systemd"], ["--no-systemd", "--root", "/"]]
)
def test_a_test_root_never_mixes_with_the_real_system(main, capsys, argv):
    assert main("install", *argv) == 2
    assert "go together" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["install", "update", "uninstall", "check"])
def test_the_real_system_needs_root(main, capsys, action):
    assert main(action) == 2
    assert "sudo" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["", "{}", "[]", '{"user": "daemon"}'])
def test_a_bad_host_file(site, text):
    (site.local / "host.json").write_text(text)
    refuses(site.installer, "host.json")


@pytest.mark.parametrize("name", ["claims", "pause", "alert"])
@pytest.mark.parametrize("value", ["not/full", [], ["/bin/alert", 1], 1, None])
def test_what_the_controller_needs_from_the_host_file(site, name, value):
    site.save_host(**{name: value})
    refuses(site.installer, "host.json")
    del site.host[name]
    site.save_host()
    refuses(site.installer, "host.json", name)


@pytest.fixture
def supplies(site):
    """Two power supplies, each with a sensor and two of the four cards."""
    found = []
    for name, letters in (("left", "ab"), ("right", "cd")):
        folder = site.local / f"usb/{name}/hwmon4"
        folder.mkdir(parents=True)
        (folder / "power1_input").touch()
        sensor = str(folder.parent / "hwmon*/power1_input")
        cards = [uuid(letter) for letter in letters]
        found.append({"name": name, "sensor": sensor, "watts": 1200, "cards": cards})
    return found


def test_supplies_and_quiet_hours(site, supplies):
    site.save_host(supplies=supplies, quiet=["21:00", "07:00"])
    site.installer().install()
    assert site.installer().check() == []


@pytest.mark.parametrize("action", ["install", "check"])
def test_supplies_are_needed(site, action):
    del site.host["supplies"]
    site.save_host()
    refuses(getattr(site.installer(), action), "host.json: supplies is missing")


def test_uninstall_does_not_need_the_supplies(site):
    site.installer().install()
    site.host["supplies"] = "nonsense"
    site.save_host(quiet=1)
    site.installer().uninstall()
    assert not site.state.exists()


@pytest.mark.parametrize(
    "key, good, bad",
    [
        ("zone", "Europe/Paris", ["Nowhere/Town", "", "../x", 1, None]),
        ("ready", "/run/checked", ["", "/var/x", "/run", "/run/a/../../x", 1, None]),
    ],
)
def test_the_zone_and_the_file_of_the_host_s_check(site, key, good, bad):
    site.save_host(**{key: good})
    site.installer().plan()
    for value in bad:
        site.save_host(**{key: value})
        refuses(site.installer().plan, f"host.json: {key}")


def test_a_link_to_a_folder_of_drop_ins_stays(installed, tmp_path):
    """The maintainer may keep them elsewhere."""
    link = installed.at("etc/systemd/system/wangcoin.service.d")
    link.symlink_to(tmp_path)
    broken = installed.at("etc/systemd/system/wangcoin-market.service.d")
    broken.symlink_to(tmp_path / "gone")
    assert check(installed) == []
    installed.installer().update()
    assert link.is_symlink() and broken.is_symlink()


NO_SUPPLIES = [None, {}, "x", 1, [1], ["x"], [None], [[]]]


@pytest.mark.parametrize("value", NO_SUPPLIES)
def test_supplies_that_are_no_supplies(site, value):
    site.save_host(supplies=value)
    refuses(site.installer().plan, "host.json: supplies")


NO_SUPPLY = [
    *({"name": name} for name in ("", "a\nb", "right", 1, None)),
    *(
        {"sensor": sensor}
        for sensor in ("", "power1_input", "/no/such/sensor", 1, None)
    ),
    *({"watts": watts} for watts in (0, -1, 99, 1.2, 1200.5, 1_200_000, "1200", True)),
    {"watts": None},
    *({"cards": cards} for cards in (None, 1, "", {}, "x", [1], [None], [[]])),
    {"limit": 1},
]


@pytest.mark.parametrize("change", NO_SUPPLY)
def test_a_supply_with_nonsense(site, supplies, change):
    supplies[0] |= change
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, "host.json: supplies")


@pytest.mark.parametrize("key", ["name", "sensor", "watts", "cards"])
def test_a_supply_without_a_key(site, supplies, key):
    del supplies[1][key]
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, "host.json: supplies")


def test_a_sensor_that_fits_two_files(site, supplies):
    supplies[0]["sensor"] = str(site.local / "usb/*/hwmon*/power1_input")
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, "2 files")


def test_a_sensor_of_heat(site, supplies):
    """Nor a pattern that fits the right file now and could fit such a one later."""
    file = Path(supplies[0]["sensor"].replace("*", "4"))
    (file.parent / "temp1_input").touch()
    for name in ("temp1_input", "p*1_input"):
        supplies[0]["sensor"] = str(file.with_name(name))
        site.save_host(supplies=supplies)
        refuses(site.installer().plan, "a sensor")


def test_a_sensor_that_is_a_folder_or_that_of_another_supply(site, supplies):
    sensor = supplies[0]["sensor"]
    folder = Path(sensor.replace("*", "4")).with_name("power2_input")
    folder.mkdir()
    supplies[0]["sensor"] = str(folder)
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, "sensor")
    supplies[0]["sensor"] = supplies[1]["sensor"].replace("hwmon*", "hwmon?")
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, "same name or sensor")


def test_every_card_is_in_one_supply(site, supplies):
    supplies[0]["cards"] = [uuid("a")]
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, f"{uuid('b')} is in 0")
    supplies[0]["cards"] = [uuid(letter) for letter in "abd"]
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, f"{uuid('d')} is in 2")
    supplies[0]["cards"] = [uuid(letter) for letter in "abe"]
    site.save_host(supplies=supplies)
    refuses(site.installer().plan, uuid("e"), "does not list")


def test_a_card_without_a_uuid_yet(site, supplies):
    """After a boot, until something has opened the GPUs."""
    site.save_host(supplies=supplies)
    [file] = site.paths.gpus.glob("0000:0a:00.0/information")
    file.write_text(file.read_text().replace(uuid("a"), "GPU-???"))
    refuses(site.installer().plan, "nvidia-smi")


NO_HOURS = [None, [], "21:00", ["21:00"], ["21:00", "7:00"], ["24:00", "07:00"]]
NO_HOURS += [["07:00", "07:00"], ["21:00", "07:60"], [21, 7], ["21:00\n", "07:00"]]
NO_HOURS += [["21:00", "07:01"], ["09:00", "20:00"], ["01:00", "00:30"]]  # too long


@pytest.mark.parametrize("value", NO_HOURS)
def test_quiet_hours_that_are_none(site, value):
    site.save_host(quiet=value)
    refuses(site.installer().plan, "host.json: quiet")


def test_the_admission_lock_is_made_if_it_is_missing(site):
    """gpu-yield makes it only when it first needs it."""
    lock = site.at("run/gpu-admission.lock")
    site.save_host(install_locks=[*site.host["install_locks"][:-1], str(lock)])
    site.installer().install()
    assert lock.stat().st_mode == stat.S_IFREG | 0o644
    assert site.owners["run/gpu-admission.lock"] == (site.host["user"], None)
    before = lock.stat().st_ino
    site.installer().uninstall()
    assert lock.stat().st_ino == before


@pytest.mark.parametrize("umask", [0o077, 0o027, 0])
def test_modes_do_not_depend_on_the_umask(site, umask):
    site.real_profile()
    old = os.umask(umask)
    try:
        site.installer().install()
        assert os.umask(umask) == umask  # put back
    finally:
        os.umask(old)
    assert site.installer().check() == []
    wide = [
        path
        for path in site.at("opt/wangcoin").rglob("*")
        if not path.is_symlink() and path.stat().st_mode & 0o777 not in (0o755, 0o644)
    ]
    assert wide == []


@pytest.mark.parametrize("name", ["gpu-admission.lock", "run.lock"])
def test_no_lock_file_is_made_through_a_link_or_for_another_name(site, name):
    lock = site.locks["admission"].with_name(name)
    target = lock.with_name("elsewhere")
    if name == "gpu-admission.lock":
        lock.symlink_to(target)
    else:
        lock.unlink()
    site.save_host(install_locks=[*site.host["install_locks"][1:], str(lock)])
    refuses(site.installer().install, "cannot lock", name)
    assert not target.exists() and (lock.is_symlink() or not lock.exists())


def test_a_relative_gpu_yield(site):
    site.save_host(gpu_yield="bin/gpu-yield")
    refuses(site.installer, "not a full path")


def test_how_to_collect_a_rest_goes_only_for_the_address_of_then(installed):
    file = installed.state / "money/leftovers.json"
    rest = {"balance": 4.0, "text": "set it to 3.9", "normal": 5}
    flush = {"threshold": 3.9, "until": 2e9}
    before = {"pearl": rest | {"flush": flush}, "opal": rest | {"flush": None}, "x": 1}
    file.write_text(json.dumps(before))
    file.chmod(0o640)
    installed.installer().update()
    after = json.loads(file.read_text())
    text = after["pearl"].pop("text")
    assert "4.0 coins" in text and "wait for the next check" in text
    assert after["pearl"] == {"balance": 4.0, "normal": 5, "flush": None}
    assert (after["opal"], after["x"]) == (before["opal"], 1)
    assert file.stat().st_mode & 0o777 == 0o640
    for text in ("no json", "[]", '{"a": 5}'):
        file.write_text(text)
        installed.installer().update()
        assert file.read_text() == text


@pytest.mark.parametrize("since", ["update", "a new installation"])
def test_another_miner_needs_another_name(site, since):
    """Benchmarks and trials are kept under the name, also over an uninstall."""
    file = site.archive(*GOOD)
    other = {"file": file, "argv": [f"{MINER}/kit/miner", "@ADDRESS@", "--other"]}
    site.real_profile("coin-a", file=file)
    site.installer().install()
    (site.state / "state/rates.json").write_text("{}")
    if since == "a new installation":
        site.installer().uninstall()

    def again():
        getattr(site.installer(), "update" if since == "update" else "install")()

    site.real_profile("coin-a", **other)
    before = site.tree()
    refuses(again, "coin-a", "a name of its own")
    assert site.tree() == before
    site.real_profile("coin-b", **other)
    again()
    site.real_profile("coin-a", file=file)  # the first one may come back
    site.installer().update()
    marks = json.loads((site.state / "state/profiles.json").read_text())
    assert sorted(marks) == ["coin-a", "coin-b"]


def test_an_unfinished_installation_knows_the_miners_too(site):
    file = site.archive(*GOOD)
    site.real_profile("coin-a", file=file)
    site.installer().install()
    (site.state / "untried").touch()  # as if killed before its trial job had ended
    argv = [f"{MINER}/kit/miner", "@ADDRESS@", "--other"]
    site.real_profile("coin-a", file=file, argv=argv)
    refuses(site.installer().install, "coin-a", "a name of its own")


def test_a_history_of_miners_that_cannot_be_read(installed):
    (installed.state / "state/profiles.json").write_text("{")
    refuses(installed.installer().update, "cannot understand", "profiles.json")


def test_nothing_belongs_to_a_user_or_group_that_does_not_exist(tmp_path):
    me = pwd.getpwuid(os.getuid()).pw_name
    assert install.belongs(tmp_path, me)
    assert not install.belongs(tmp_path, "nobody-has-this-name")
    assert not install.belongs(tmp_path, me, "nobody-has-this-name")


def test_check_names_a_payout_record_the_market_job_cannot_read(site):
    site.real_profile()
    site.installer().install()
    assert site.installer().check() == []
    site.owners["etc/wangcoin/payout/coin.json"] = ("root", "root")
    assert site.installer().check() == [
        "not wangcoin-money's: /etc/wangcoin/payout/coin.json"
    ]


def test_other_endpoints_need_no_other_name(installed):
    installed.profile("fake", endpoints={"two": "two.example:1"})
    installed.installer().update()
    assert installed.installer().check() == []


def test_the_fee_server_of_krig_needs_no_other_name(site, monkeypatch):
    """The repository's profile, on a host that got it before it had that endpoint."""
    name = "pearl-lucky-krig"
    shipped = (REPO / f"profiles/{name}.json").read_text()
    before = json.loads(shipped)
    del before["endpoints"]["prl-devfee"]

    def unpack(archive, sha256, into):  # its archive is not in the public repository
        into.mkdir()
        site.program(into / "krig-miner")

    monkeypatch.setattr(install, "unpack", unpack)
    record = {"address": address("prl")}
    (site.local / "payout/pearl.json").write_text(json.dumps(record))
    site.save_host(profiles=[name])
    file = site.repo / f"profiles/{name}.json"
    marks = site.state / "state/profiles.json"
    file.write_text(json.dumps(before))
    site.installer().install()
    mark = json.loads(marks.read_text())[name]
    file.write_text(shipped)
    site.installer().update()
    assert json.loads(marks.read_text())[name] == mark
    assert site.at("opt/wangcoin/etc/hosts").read_text() == (
        "127.0.0.1 localhost\n"
        "127.1.0.1 pearl-us-west.luckypool.io\n"
        "127.1.0.2 prl-devfee.kryptex.network\n"
    )
    drop_in = site.at("etc/systemd/system/wangcoin-miner@.service.d/endpoints.conf")
    sockets = "wangcoin-fwd-luckypool@%i.socket wangcoin-fwd-prl-devfee@%i.socket"
    assert drop_in.read_text().splitlines()[-3:] == [
        "[Unit]",
        f"Requires={sockets}",
        f"After={sockets}",
    ]
    assert site.installer().check() == []


LUCKY = ["pearl-lucky-krig", "pearl-lucky-onezerominer"]
KRYPTEX = ["pearl-kryptex-krig", "pearl-kryptex-onezerominer"]


def shipped(site, monkeypatch, *names):
    """The repository's profiles of Pearl, with a made-up address and miners."""
    programs = {}
    for name in names:
        shutil.copy(REPO / f"profiles/{name}.json", site.repo / "profiles")
        miner = json.loads((REPO / f"profiles/{name}.json").read_text())["miner"]
        folder = f"/{install.OPT}/miners/{miner['dir']}/"
        programs[miner["dir"]] = miner["argv"][0].removeprefix(folder)

    def unpack(archive, sha256, into):  # the archives are not in the public repository
        program = into / programs[into.name]
        program.parent.mkdir(parents=True)
        site.program(program)

    monkeypatch.setattr(install, "unpack", unpack)
    record = {"address": address("prl")}
    (site.local / "payout/pearl.json").write_text(json.dumps(record))


@pytest.mark.parametrize(
    "names, refused, pools",
    [
        ([LUCKY[0], KRYPTEX[0]], KRYPTEX[0], ("kryptex", "luckypool")),
        ([KRYPTEX[1], *LUCKY], LUCKY[0], ("luckypool", "kryptex")),
        ([*LUCKY, KRYPTEX[1]], KRYPTEX[1], ("kryptex", "luckypool")),
    ],
)
def test_the_profiles_of_two_pools_are_not_installed_together(
    site, monkeypatch, names, refused, pools
):
    shipped(site, monkeypatch, *names)
    site.save_host(profiles=names)
    before = site.tree()
    refuses(
        site.installer().install,
        f"profile {refused}: its pool is {pools[0]}, and another profile mines "
        f"pearl at {pools[1]}: all profiles of a coin must name one pool",
    )
    assert site.tree() == before


def test_the_pool_is_changed_by_installing_other_profiles(site, monkeypatch):
    shipped(site, monkeypatch, *LUCKY, *KRYPTEX)
    site.save_host(profiles=LUCKY)
    site.installer().install()
    decision = site.state / "money/decision.json"
    decision.write_text("{}")  # made for the other pool
    site.save_host(profiles=KRYPTEX)
    site.installer().update()
    assert site.installer().check() == []
    assert not decision.exists()
    assert names(site.at("opt/wangcoin/profiles")) == " ".join(KRYPTEX)
    endpoints = names(site.at("opt/wangcoin/endpoints"))
    assert endpoints == "kryptex ozm-fee-hero prl-devfee"
    assert site.at("opt/wangcoin/etc/hosts").read_text() == (
        "127.0.0.1 localhost\n"
        "127.1.0.1 prl-us.kryptex.network\n"
        "127.1.0.2 hk.pearl.herominers.com\n"
        "127.1.0.3 prl-devfee.kryptex.network\n"
    )
    pool, wallet = "stratum+ssl://prl-us.kryptex.network:8048", address("prl")
    argv = site.at("opt/wangcoin/profiles/pearl-kryptex-krig/argv").read_text()
    assert f"--url\n{pool}\n--user\n{wallet}/@WORKER@\n" in argv
    argv = site.at("opt/wangcoin/profiles/pearl-kryptex-onezerominer/argv").read_text()
    assert f"--pool\n{pool}\n" in argv
    assert f"--wallet\n{wallet}\n--worker\n@WORKER@\n" in argv
    marks = json.loads((site.state / "state/profiles.json").read_text())
    assert marks.keys() == {*LUCKY, *KRYPTEX}
    assert len(set(marks.values())) == 4


@pytest.mark.parametrize("folder", ["money", "cards"])
def test_check_names_a_folder_of_somebody_else(installed, folder):
    owner = {"money": "wangcoin-money", "cards": "root"}[folder]
    installed.owners[f"var/lib/wangcoin/{folder}"] = ("nobody", None)
    assert installed.installer().check() == [
        f"not {owner}'s: /var/lib/wangcoin/{folder}"
    ]


def test_an_old_decision_does_not_go_for_what_is_installed_now(installed):
    """It was made for the profiles and payout addresses of then."""
    decision = installed.state / "money/decision.json"
    other = installed.state / "money/first.json"
    for action in ("update", "uninstall"):
        for file in (decision, other):
            file.write_text("{}")
        getattr(installed.installer(), action)()
        if action == "update":
            assert not decision.exists() and other.exists()
    installed.installer().install()
    assert not decision.exists() and other.exists()


def test_a_user_that_does_not_exist(site):
    site.save_host(user="nobody-has-this-name")
    refuses(site.installer().install, "nobody-has-this-name")


def test_a_host_file_without_locks(site):
    """Nothing would keep a GPU job from starting under the installer."""
    site.save_host(install_locks=[])
    refuses(site.installer, "install_locks")
