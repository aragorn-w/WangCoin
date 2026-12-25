"""The profiles: what the installer, `launch`, `forward` and the market job rely on.

A checked archive in local/miners/, which no public copy has, is compared as well.
"""

import hashlib
import json
import re
import tarfile
from pathlib import Path

import pytest

from wangcoin import market

REPOSITORY = Path(__file__).resolve().parents[2]
MINERS = REPOSITORY / "local/miners"
TEXTS = {file.stem: file.read_text() for file in REPOSITORY.glob("profiles/*.json")}
PROFILES = {name: json.loads(text) for name, text in TEXTS.items()}
REAL = {name: profile for name, profile in PROFILES.items() if name != "fake"}

# Every option a miner gets, and what its value may be. They are what keeps a miner from
# reporting to its maker, updating itself, opening a port, changing clocks, mining on the
# CPU or starting itself again, so an option more or less needs a look here first.
OPTIONS = {
    "onezerominer": {
        "--algo": "pearlhash",
        "--pool": ".+",
        "--no-cert-validation": "",
        "--wallet": "@ADDRESS@",
        "--worker": "@WORKER@",
        "--disable-telemetry": "",
        "--disable-pearlhash-telemetry": "",
        "--api-disable": "",
        "--disable-amd": "",
        "--stats-interval": "300",
    },
    "krig": {
        "--coin": "pearl",
        "--url": ".+",
        "--user": "@ADDRESS@[./]@WORKER@",
        "--no-telemetry": "",
        "--no-tui": "",
        "--no-rocm": "",
        "--no-intel": "",
    },
    "bzminer": {
        "--algo": "pearl",
        "--pool": ".+",
        "--wallet": "@ADDRESS@",
        "--worker": "@WORKER@",
        "--pass": "x",
        "--pearl-mode": "x8|k3",
        "--cpu": "0",
        "--config": "/tmp/bzminer.txt",  # does not exist; the archive holds a config.txt
        "--logfile": "/dev/null",
        "--output": "log",
        "--no-color": "",
        "--log-table-interval": "300000",
        "--auto-update": "off",
        "--plugin-update": "off",
        "--earnings-interval": "0",
        "--set http_enabled": "false",
        "--disable_udp": "",
        "--cpu-metrics": "0",
        "--oc-saved": "0",
        "--oc-card-defaults": "0",
        "--no-watchdog": "",
        "--stall-guard": "off",
    },
}

# Every host and port a profile's miner is carried to; it reaches nothing else. An
# endpoint more or less is a way out of its sandbox, so it needs a look here first.
# Two miners have more, which the owner agreed to. KRig: while it cannot reach its maker's
# fee server, the card stands idle for longer than the fee would have taken. OneZeroMiner
# begins to mine only once it is connected to one of its maker's fee pools. It looks for
# 16 names in turn, seen on the host on 2026-12-23. All five starts connected to this one
# within half a minute; two more that were open as well (Kryptex, ports 7048 and 8048)
# were not used.
ENDPOINTS = {
    "fake": {"fake": "one.one.one.one:443"},
    "pearl-kryptex-krig": {
        "kryptex": "prl-us.kryptex.network:8048",
        "prl-devfee": "prl-devfee.kryptex.network:8048",
    },
    "pearl-kryptex-onezerominer": {
        "kryptex": "prl-us.kryptex.network:8048",
        "ozm-fee-hero": "hk.pearl.herominers.com:1200",
    },
    "pearl-lucky-bzminer": {"luckypool": "pearl-us-west.luckypool.io:3360"},
    "pearl-lucky-krig": {
        "luckypool": "pearl-us-west.luckypool.io:3360",
        "prl-devfee": "prl-devfee.kryptex.network:8048",
    },
    "pearl-lucky-onezerominer": {
        "luckypool": "pearl-us-west.luckypool.io:3360",
        "ozm-fee-hero": "hk.pearl.herominers.com:1200",
    },
}


def each_real(test):
    return pytest.mark.parametrize("name", sorted(REAL))(test)


def options(argv: list[str]) -> dict[str, str]:
    """Option -> value; `--set name=value` counts as an option `--set name`."""
    found, words = {}, argv[1:]
    while words:
        option = words.pop(0)
        assert re.fullmatch(r"--[a-z_-]+", option)
        value = words.pop(0) if words and not words[0].startswith("-") else ""
        if option == "--set":
            name, _, value = value.partition("=")
            option = f"--set {name}"
        assert option not in found
        found[option] = value
    return found


def test_the_three_pearl_miners_are_there():
    for miner in ("onezerominer", "krig", "bzminer"):
        profile = REAL[f"pearl-lucky-{miner}"]
        assert miner == profile["miner"]["dir"].partition("-")[0]
        assert (profile["coin"], profile["pool"]) == ("pearl", "luckypool")
        # none of these versions is known to mine Pearl after its FP8 fork
        assert profile["runs_after_fork"] is False


# What a miner's profile for Kryptex has in place of LuckyPool's.
AT_KRYPTEX = {
    "krig": {
        "--url": "stratum+ssl://prl-us.kryptex.network:8048",  # North America, TLS
        "--user": "@ADDRESS@/@WORKER@",  # as this pool wants it
    },
    "onezerominer": {"--pool": "stratum+ssl://prl-us.kryptex.network:8048"},
}


@pytest.mark.parametrize("miner", sorted(AT_KRYPTEX))
def test_a_miner_mines_at_kryptex_as_it_does_at_luckypool(miner):
    """The same miner with the same options; only the pool and its login differ."""
    lucky, kryptex = REAL[f"pearl-lucky-{miner}"], REAL[f"pearl-kryptex-{miner}"]
    assert (kryptex["coin"], kryptex["pool"]) == ("pearl", "kryptex")
    assert kryptex["runs_after_fork"] is False
    argv = kryptex["miner"]["argv"]
    assert options(argv) == options(lucky["miner"]["argv"]) | AT_KRYPTEX[miner]
    assert argv[0] == lucky["miner"]["argv"][0]
    for key in ("dir", "url", "archive", "sha256"):
        assert kryptex["miner"][key] == lucky["miner"][key]
    fees = lucky["endpoints"].keys() - {"luckypool"}
    assert kryptex["endpoints"].keys() == fees | {"kryptex"}
    for key in ("address_prefix", "exchange"):
        assert kryptex[key] == lucky[key]


def test_a_pool_the_market_job_can_read():
    assert {profile["pool"] for profile in REAL.values()} == set(market.POOL_KEEPS_DAYS)


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_name_is_the_file_name(name):
    assert re.fullmatch(r"[a-z0-9-]+", name)
    assert PROFILES[name]["name"] == name


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_holds_no_payout_address_and_no_ip_address(name):
    assert "prl1" not in TEXTS[name].lower()
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", TEXTS[name])
    assert not re.search(r"::|[0-9a-fA-F]+:[0-9a-fA-F]+:", TEXTS[name])


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_endpoints_are_names_with_ports(name):
    assert PROFILES[name]["endpoints"]
    for endpoint, address in PROFILES[name]["endpoints"].items():
        assert re.fullmatch(r"[a-z0-9-]+", endpoint)
        host, port = re.fullmatch(r"(\S+):([1-9]\d*)", address).groups()
        assert re.fullmatch(r"([a-z0-9-]+\.)+[a-z]+", host)
        assert int(port) < 65536


def test_an_endpoint_name_has_one_address():
    addresses = {}
    for profile in PROFILES.values():
        for endpoint, address in profile["endpoints"].items():
            assert addresses.setdefault(endpoint, address) == address


def test_the_endpoints_are_the_reviewed_ones():
    found = {name: profile["endpoints"] for name, profile in PROFILES.items()}
    assert found == ENDPOINTS


@each_real
def test_the_miner_is_pinned(name):
    miner = REAL[name]["miner"]
    assert re.fullmatch(r"[a-z0-9.-]+", miner["dir"])
    assert ".." not in miner["dir"]
    assert re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.tar\.gz", miner["archive"])
    assert re.fullmatch(r"[0-9a-f]{64}", miner["sha256"])
    folder, _, file = miner["url"].rpartition("/")
    assert re.fullmatch(r"https://([a-z0-9-]+\.)+[a-z]+/[A-Za-z0-9_./-]+", folder)
    assert file == miner["archive"]


@each_real
def test_the_command_line(name):
    miner, endpoints = REAL[name]["miner"], REAL[name]["endpoints"]
    argv = miner["argv"]
    assert argv[0].startswith(f"/opt/wangcoin/miners/{miner['dir']}/")
    # argv is installed as a file with one argument per line
    assert all(argument and argument.isprintable() for argument in argv)
    line = " ".join(argv)
    assert line.count("@ADDRESS@") == line.count("@WORKER@") == 1
    assert "@" not in line.replace("@ADDRESS@", "").replace("@WORKER@", "")
    # it mines at the pool whose payouts are checked
    pool = "stratum+ssl://" + endpoints[REAL[name]["pool"]]
    assert [argument for argument in argv if "://" in argument] == [pool]


@each_real
def test_the_options_are_the_reviewed_ones(name):
    miner = REAL[name]["miner"]
    allowed = OPTIONS[miner["dir"].partition("-")[0]]
    found = options(miner["argv"])
    assert set(found) == set(allowed)
    for option, value in found.items():
        assert re.fullmatch(allowed[option], value), option


@each_real
def test_what_the_market_job_reads(name):
    profile = REAL[name]
    exchange = profile["exchange"]
    assert re.fullmatch(r"[a-z0-9]+", profile["coin"])
    assert re.fullmatch(r"[a-z0-9]+", profile["pool"])
    assert profile["pool"] in profile["endpoints"]
    assert isinstance(profile["runs_after_fork"], bool)
    assert re.fullmatch(r"[a-z]+", profile["address_prefix"])
    for key in ("asset", "network", "pair", "status", "second"):
        assert exchange[key] and isinstance(exchange[key], str)
    assert 0 < exchange["sell_fee"] < 0.02


def test_pearl_is_never_confused_with_the_other_prl():
    for profile in REAL.values():
        if profile["coin"] == "pearl":
            assert profile["exchange"] == {
                "asset": "PEARL",
                "network": "Pearl",
                "pair": "PEARLUSD",
                "status": "Pearl (PEARL)",
                "second": "PEARL-USD",
                "sell_fee": 0.008,
            }
            assert profile["address_prefix"] == "prl"


@each_real
def test_the_checked_archive_holds_the_program(name):
    miner = REAL[name]["miner"]
    if not MINERS.exists():
        pytest.skip("no local/miners/ here")
    archive = MINERS / miner["archive"]
    with archive.open("rb") as file:
        assert hashlib.file_digest(file, "sha256").hexdigest() == miner["sha256"]
    program = miner["argv"][0].removeprefix(f"/opt/wangcoin/miners/{miner['dir']}/")
    with tarfile.open(archive) as tar:
        member = tar.getmember(program)
    assert member.isreg() and member.mode & 0o111
