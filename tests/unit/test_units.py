"""The unit files: systemd accepts them, and they keep what the sandbox depends on."""

import configparser
import re
import subprocess
from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[2] / "units"
MINER_UNIT = UNITS / "wangcoin-miner@.service"
NET_UNIT = UNITS / "wangcoin-net@.service"

# Everything the miner may see of the host. An addition here is a decision.
BIND_SOURCES = {
    "/dev/nvidia%i",
    "/dev/nvidia-uvm",
    "/dev/nvidiactl",
    "/etc/ssl/certs",
    "/opt/wangcoin",
    "/opt/wangcoin/etc/hosts",
    "/run/wangcoin/permit/%i",
    "/usr/bin/dash",
    "/usr/bin/flock",
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/usr/share/ca-certificates",
    "/var/lib/wangcoin/cards/%i",
    "/var/lib/wangcoin/holds/%i",
    "/var/lib/wangcoin/state/residue",
}


def settings(unit: Path) -> list[tuple[str, str]]:
    return re.findall(r"^(\w+)=(.*)$", unit.read_text(), re.MULTILINE)


def words(unit: Path, *names: str) -> list[str]:
    return [w for name, value in settings(unit) if name in names for w in value.split()]


def render(folder: Path) -> list[Path]:
    """The units as the installer writes them, but with a user that exists here."""
    files = []
    for source in sorted(UNITS.iterdir()):
        if source.suffix == ".conf":
            continue
        name = re.sub(r"^fwd(\.\w+)\.in$", r"wangcoin-fwd-pool@\1", source.name)
        text = source.read_text().replace("@USER@", "daemon")
        text = re.sub(r"^User=wangcoin-.*$", "User=daemon", text, flags=re.MULTILINE)
        text = text.replace("@ENDPOINT@", "pool").replace("@LISTEN@", "127.1.0.1:3360")
        files.append(folder / name)
        files[-1].write_text(text)
    return files


def test_systemd_accepts_them(tmp_path):
    files = render(tmp_path)
    assert len(files) == 9
    # The colon keeps the default paths; without them sysinit.target is not found.
    env = {"PATH": "/usr/bin:/bin", "SYSTEMD_UNIT_PATH": f"{tmp_path}:"}
    done = subprocess.run(
        ["systemd-analyze", "verify", *files], env=env, capture_output=True, text=True
    )
    allowed = re.compile(r".*: Command /opt/wangcoin/\S+ is not executable: .*")
    said = (done.stdout + done.stderr).splitlines()
    assert [line for line in said if not allowed.fullmatch(line)] == []
    assert done.returncode == (1 if said else 0)  # it ran to its end


def test_programs_start_in_the_sandbox_file_system(tmp_path):
    binds = [
        bind.partition(":")
        for bind in words(MINER_UNIT, "BindReadOnlyPaths")
        if bind.startswith("/usr/")  # the rest exists only once installed
    ]
    script = ["set -e", f"mount -t tmpfs none {tmp_path}"]
    for source, _, target in binds:
        to = f"{tmp_path}{target or source}"
        if Path(source).is_dir():
            script.append(f"mkdir -p {to}")
        else:
            script.append(f"mkdir -p $(dirname {to}); touch {to}")
        script.append(f"mount --rbind {source} {to}")
    script += [
        f"chroot {tmp_path} /usr/bin/flock --version",
        f"chroot {tmp_path} /bin/sh -c :",
    ]
    done = subprocess.run(
        ["unshare", "-rm", "sh", "-c", "\n".join(script)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


def test_the_miner_sees_only_what_is_listed():
    binds = words(MINER_UNIT, "BindReadOnlyPaths", "BindPaths")
    assert {bind.partition(":")[0] for bind in binds} == BIND_SOURCES
    assert "TemporaryFileSystem=/:ro" in MINER_UNIT.read_text().splitlines()
    writable = {f"/dev/nvidia{name}" for name in ("%i", "ctl", "-uvm")}
    assert set(words(MINER_UNIT, "BindPaths")) == writable
    assert {value for name, value in settings(MINER_UNIT) if name == "DeviceAllow"} == {
        f"{node} rw" for node in writable
    }


def test_what_systemd_mounts_by_itself_is_hidden():
    """/run, and what names other processes: the cgroup tree and the list of locks."""
    assert "/run:ro,mode=0000" in words(MINER_UNIT, "TemporaryFileSystem")
    hidden = {"/sys/fs/cgroup", "/proc/locks"}
    devices = {"/dev/pts", "/dev/mqueue", "/dev/hugepages"}
    assert set(words(MINER_UNIT, "InaccessiblePaths")) == hidden | devices


def test_the_miner_ends_for_good_and_with_its_controller():
    miner = settings(MINER_UNIT)
    assert ("Restart", "no") in miner
    assert ("KillSignal", "SIGKILL") in miner
    assert "wangcoin.service" in words(MINER_UNIT, "BindsTo")
    assert "wangcoin.service" in words(MINER_UNIT, "After")


def test_a_missing_permit_is_a_failed_start():
    """And not one that is skipped, as it would be with a condition: after a restart of
    the controller that left the card's network running, and nothing was mined there."""
    values = [value for name, value in settings(MINER_UNIT) if "Condition" in name]
    assert values == ["/var/lib/wangcoin/enabled"]
    assert "/run/wangcoin/permit/%i:/permit" in words(MINER_UNIT, "BindReadOnlyPaths")


def test_a_miner_is_the_first_to_go():
    """When the host's memory runs out, and when others want the disk."""
    miner = settings(MINER_UNIT)
    assert ("OOMScoreAdjust", "1000") in miner
    assert ("IOSchedulingClass", "idle") in miner
    # Needs a scheduler that knows weights; IOSchedulingClass= works with more of them.
    assert not [file for file in UNITS.iterdir() if words(file, "IOWeight")]


def test_the_miners_have_a_journal_of_their_own():
    """So whatever they write takes no room from the host's."""
    named = {file.name: words(file, "LogNamespace") for file in UNITS.iterdir()}
    # The forwarder writes a line for every connection that a miner makes too many.
    own = {MINER_UNIT.name: ["wangcoin"], "fwd.service.in": ["wangcoin"]}
    assert {name: x for name, x in named.items() if x} == own
    for name in own:
        limits = {
            ("LogRateLimitIntervalSec", "30s"),
            ("LogRateLimitBurst", "200"),
        }
        assert limits <= set(settings(UNITS / name))
    config = configparser.ConfigParser()
    config.optionxform = str
    config.read_string((UNITS / "journald.conf").read_text())
    assert {name: dict(config[name]) for name in config.sections()} == {
        "Journal": {
            "SystemMaxUse": "50M",
            "RuntimeMaxUse": "16M",
            "LineMax": "1K",
            "MaxRetentionSec": "7day",
            "MaxFileSec": "1day",
            "ForwardToWall": "no",
        }
    }


def test_both_ask_for_the_shared_namespaces():
    for unit in (MINER_UNIT, NET_UNIT):
        assert {("PrivateNetwork", "yes"), ("PrivateIPC", "yes")} <= set(settings(unit))
    for unit in (MINER_UNIT, UNITS / "fwd.socket.in"):
        assert words(unit, "JoinsNamespaceOf") == ["wangcoin-net@%i.service"]


def test_the_forwarder_ends_with_its_miner():
    unit = UNITS / "fwd.service.in"
    # when the miner is stopped, and when it ends by itself
    for name in ("PartOf", "StopPropagatedFrom"):
        assert words(unit, name) == ["wangcoin-miner@%i.service"]
    assert "StopWhenUnneeded" not in dict(settings(unit))
    for unit in (NET_UNIT, UNITS / "fwd.socket.in"):
        assert ("StopWhenUnneeded", "yes") in settings(unit)


def test_a_miner_starts_in_a_folder_of_its_own_that_it_may_write_to():
    """Some make a folder where they are started; `/` is read-only."""
    assert words(MINER_UNIT, "WorkingDirectory") == ["/tmp"]
    assert "/tmp:size=512M,mode=1777" in words(MINER_UNIT, "TemporaryFileSystem")


def test_a_stop_of_the_miner_unit_ends_its_network():
    """Also when no miner runs: a start that ends with a failed dependency leaves the
    network up, and the controller may stop no other unit."""
    assert words(NET_UNIT, "PartOf") == ["wangcoin-miner@%i.service"]


@pytest.mark.parametrize(
    "name",
    ["fwd.service.in", "fwd.socket.in", "wangcoin.service"]
    + ["wangcoin-miner@.service", "wangcoin-net@.service"],
)
def test_quick_restarts_are_never_refused(name):
    assert ("StartLimitIntervalSec", "0") in settings(UNITS / name)


def test_no_slice_is_below_the_miners_slice():
    slices = {file.name for file in UNITS.glob("*.slice")}
    assert slices == {"wangcoin.slice", "wangcoinfwd.slice"}
    used = {word for file in UNITS.iterdir() for word in words(file, "Slice")}
    assert used == slices


def test_only_the_controller_and_the_timer_start_at_boot():
    enabled = {f.name for f in UNITS.iterdir() if "[Install]" in f.read_text()}
    assert enabled == {"wangcoin.service", "wangcoin-market.timer"}


def test_only_the_market_job_receives_the_key():
    for file in UNITS.iterdir():
        market = file.name == "wangcoin-market.service"
        assert ("Credential" in file.read_text()) == market


def test_users(tmp_path):
    """systemd-sysusers makes every user that a unit names, and no other."""
    (tmp_path / "etc").mkdir()
    done = subprocess.run(
        ["unshare", "-r", "systemd-sysusers", "--root", tmp_path]
        + [UNITS / "sysusers.conf"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    passwd = (tmp_path / "etc/passwd").read_text().splitlines()
    made = {line.split(":")[0]: line.split(":")[5:] for line in passwd}
    named = {word for file in UNITS.iterdir() for word in words(file, "User")}
    named = {name.replace("%i", str(i)) for name in named for i in range(4)}
    assert set(made) == named - {"@USER@"}
    assert set(map(tuple, made.values())) == {("/", "/usr/sbin/nologin")}
