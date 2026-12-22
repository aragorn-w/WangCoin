"""For every test: the package on the path, and `host`, a machine of temporary files."""

import contextlib
import dataclasses
import itertools
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wangcoin.cards import Paths  # noqa: E402

BOOT = "11111111-2222-3333-4444-555555555555"
EARLIER_BOOT = "99999999-2222-3333-4444-555555555555"
# PCI address -> (letter of the UUID, minor); the orders differ, as on real machines
GPUS = {
    "0000:0a:00": ("a", 2),
    "0000:1b:00": ("b", 3),
    "0000:2c:00": ("c", 0),
    "0000:3d:00": ("d", 1),
}


def uuid(letter: str) -> str:
    return f"GPU-{letter * 8}-0000-0000-0000-{'0' * 12}"


class Host:
    """An installed host: four cards, no registrations, no miner has run yet."""

    def __init__(self, root: Path):
        self.root = root
        self.serial = itertools.count()
        self.paths = Paths(
            state=root / "state",
            run=root / "run",
            cgroup=root / "cgroup",
            gpus=root / "gpus",
            locks=root / "locks",
            dpkg=root / "dpkg",
            boot_id=BOOT,
            driver=root / "driver",
        )
        p = self.paths
        for folder in (p.run / "permit", p.cgroup, p.gpus, p.dpkg, p.state / "cards"):
            folder.mkdir(parents=True)
        for folder in ("residue", "gpu-error"):
            (p.state / "state" / folder).mkdir(parents=True)
        (p.state / "money").mkdir()
        (p.state / "holds/maintenance").mkdir(parents=True)
        for slot, (letter, minor) in GPUS.items():
            self.gpu(slot, uuid(letter), minor)
            (p.state / f"cards/{minor}").touch()
            (p.state / f"holds/{minor}").mkdir()
        for file in ("state/sampler", "dpkg/lock", "dpkg/lock-frontend", "locks"):
            (root / file).touch()
        (p.cgroup / "cgroup.controllers").write_text("cpu io memory pids\n")
        p.driver.write_text("600.10\n")

    def gpu(self, slot: str, name: str, minor: int) -> None:
        folder = self.paths.gpus / f"{slot}.0"
        folder.mkdir()
        (folder / "information").write_text(
            f"Model: \t\t NVIDIA GeForce RTX 3090\nGPU UUID: \t {name}\n"
            f"Bus Location: \t {slot}.0\nDevice Minor: \t {minor}\nGPU Excluded:\t No\n"
        )

    def cgroup(self, path: str, populated: bool) -> Path:
        """Creates or changes one cgroup, for example "/system.slice/x.scope"."""
        folder = self.paths.cgroup / path.lstrip("/")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cgroup.events").write_text(f"populated {int(populated)}\nfrozen 0\n")
        return folder

    def hold(
        self, where, kind="cgroup", target="/system.slice/x.scope", boot=BOOT
    ) -> Path:
        """Writes one registration; `where` is a minor or "maintenance"."""
        name = f"{kind}-{boot[:8]}-81-{next(self.serial):08x}"
        file = self.paths.state / f"holds/{where}/{name}"
        file.write_text(f"{boot}\n{kind}\n{target}\n{target.rpartition('/')[2]}\n")
        file.chmod(0o600)
        return file

    @contextlib.contextmanager
    def locked(self, path: Path, shared: bool = False):
        """Another process holds the lock file `path` inside the `with`."""
        mode = "-s" if shared else "-x"
        with subprocess.Popen(
            ["flock", "-n", mode, path, "sh", "-c", "echo held; read _"],
            stdin=subprocess.PIPE,  # closed at the end of the `with`, which ends `read`
            stdout=subprocess.PIPE,
        ) as holder:
            assert holder.stdout.readline() == b"held\n"
            yield

    def changed(self, **paths) -> Paths:
        return dataclasses.replace(self.paths, **paths)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)
