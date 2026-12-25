import fcntl
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

import pytest
from conftest import BOOT, EARLIER_BOOT, uuid

from wangcoin import controller, market, status
from wangcoin.cards import holds, miner_unit
from wangcoin.payout import First

HOUR, DAY = 3600, 86400
NOW = 1_800_014_400.0  # 12:00 UTC
SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# render


def card(doing="waiting", why="unused for 120 of 600 s", **more) -> dict:
    blank = {"profile": None, "notes": [], "error": False}
    return blank | {"doing": doing, "why": why, "mined_s": 0, "hs": None} | more


def shown(**more) -> dict:
    """What `read` gives on an installed host on which nothing has happened yet."""
    return {
        "time": NOW,
        "zone": "UTC",
        "live_test": False,
        "enabled": True,
        "controller": True,
        "seen_s": 2,
        "cards": {0: card()},
        "supplies": None,
        "maintenance": [],
        "rated": None,
        "benchmark_hs": None,
        "unpaid": {},
        "last_payout": None,
        "first": {},
        "leftovers": {},
    } | more


def first_of(first: First) -> dict:
    return {"pearl/luckypool/0123456789abcdef": asdict(first)}


def lines(**more) -> list[str]:
    return status.render(shown(**more)).splitlines()


def line(start: str, **more) -> str:
    """The only line that starts like this."""
    (found,) = [text for text in lines(**more) if text.startswith(start)]
    return found


def test_everything():
    data = shown(
        cards={
            0: card(
                "mining",
                "the best of 3 that may mine",
                profile="pearl-lucky-krig",
                mined_s=8 * HOUR,
                hs=124e12,
            ),
            1: card(mined_s=27_100),
            2: card("used", "job in gpu-yield-81-ab12.scope", mined_s=60, hs=61.6e12),
            3: card(
                "out", "GPU error: Xid 79", error=True, notes=["GPU error: Xid 79"]
            ),
        },
        rated="pearl-lucky-krig",
        benchmark_hs=125e12,
        unpaid={"pearl": {"credited": 2.9, "pending": 0.31, "age": 720}},
        last_payout={"time": NOW - 3 * DAY, "coin": "pearl", "amount": 5.02},
        first=first_of(First("normal", NOW - DAY)),
        leftovers={
            "quantus": {
                "balance": 1.2,
                "expires": NOW + 12 * DAY,
                "flush": None,
                "text": "quantus: 1.2 coins are left at the pool",
            }
        },
    )
    assert status.render(data) == (
        """\
card 0  mining pearl-lucky-krig: the best of 3 that may mine
card 1  waiting: unused for 120 of 600 s
card 2  used: job in gpu-yield-81-ab12.scope
card 3  out: GPU error: Xid 79 (to clear it: wangcoin-status --clear-error 3)

mined since midnight UTC, and what the pool credited to pearl-lucky-krig in 24 h:
card 0  8.0 h  124 TH/s, 99% of the benchmark
card 1  7.5 h  not known yet
card 2  0.0 h  61.6 TH/s, 49% of the benchmark
card 3  0.0 h  not known yet

unpaid: 3.21 pearl (2.9 credited, 0.31 pending), 12 min ago
last payout: 5.02 pearl, 3 days ago
first payout of pearl at luckypool: normal, it has arrived
quantus: 1.2 coins are left at the pool; it keeps them for 12 more days
"""
    )


def test_nothing_has_happened_yet():
    assert lines()[-3:] == ["", "unpaid: not known yet", "last payout: none yet"]


def test_the_rate_says_whose_it_is():
    """After a switch it is that of the profile before, until a whole hour has passed."""
    now = {0: card("mining", "best", profile="new", hs=5.0)}
    found = lines(cards=now, rated="old")
    assert found[0] == "card 0  mining new: best"
    assert found[2].endswith("and what the pool credited to old in 24 h:")
    assert lines()[2] == "mined since midnight UTC:"
    assert lines()[3] == "card 0  0.0 h"


def supply(name="left", **more) -> dict:
    return {"name": name, "watts": 1200, "load": 812, "cards": [0, 2], "why": None} | (
        more
    )


def test_power_supplies():
    why = "its sensor does not answer"
    given = [supply(), supply("right", cards=[1], load=None, why=why)]
    given.append(supply("third", cards=[], load=None))
    assert lines(supplies=given)[1:4] == [
        "power supply left (cards: 0, 2)  812 W of 1200 W",
        "power supply right (cards: 1)  cannot be read, so no miner may run on its "
        "cards: its sensor does not answer",
        "power supply third (cards: none)  not read yet",
    ]


def test_nobody_watches_the_power():
    assert lines(supplies=[])[1].startswith("nobody watches the power")
    assert "power" not in status.render(shown(controller=False))


def test_live_test_comes_first():
    assert lines(live_test=True, controller=False)[0] == "live test running"
    assert "live" not in status.render(shown())


@pytest.mark.parametrize(
    "seen_s, text",
    [
        (61, "controller not running, last seen 61 s ago"),
        (3 * HOUR, "controller not running, last seen 3 h ago"),
        (None, "controller not running"),
    ],
)
def test_controller_not_running(seen_s, text):
    cards = {0: card("off", "")}
    assert lines(controller=False, seen_s=seen_s, cards=cards)[:2] == [
        text,
        "card 0  off",
    ]


def test_switched_off():
    text = "mining is switched off (wangcoin-start switches it on)"
    assert lines(enabled=False)[0] == text
    assert "switched off" not in status.render(shown())


def test_what_else_reserves_a_card():
    """The controller names one reason; the others would keep the card used as well."""
    notes = ["held by wolf", "job in gpu-yield-9-cd.scope"]
    used = {2: card("used", "process 4711 uses it", notes=notes)}
    text = (
        "card 2  used: process 4711 uses it; held by wolf; job in gpu-yield-9-cd.scope"
    )
    assert line("card 2  used", cards=used) == text
    used = {2: card("used", ", ".join(notes), notes=notes)}  # it named them itself
    assert line("card 2  used", cards=used) == f"card 2  used: {', '.join(notes)}"
    off = {2: card("off", "", notes=["held by wolf"])}
    assert line("card 2  off", cards=off) == "card 2  off: held by wolf"


def test_maintenance():
    text = "all cards are reserved for maintenance: job in x.scope, held by y"
    assert text in lines(maintenance=["job in x.scope", "held by y"])


@pytest.mark.parametrize(
    "hs, text",
    [
        (124.4e12, "124 TH/s"),
        (5.02e9, "5.02 GH/s"),
        (999, "999 H/s"),
        (999.7, "1 kH/s"),
        (0.0, "0 H/s"),
        (1.234e18, "1.23 EH/s"),
        (12e21, "1.2e+04 EH/s"),
    ],
)
def test_rate_without_a_benchmark(hs, text):
    found = line("card 0  0.0 h", cards={0: card(hs=hs)}, rated="x")
    assert found == f"card 0  0.0 h  {text}"


@pytest.mark.parametrize(
    "first, text",
    [
        (First(), "mining, the first one is still to come"),
        (First(blind=True), "mining, but paused until the pool answers again"),
        (
            First("waiting", NOW - 3 * HOUR),
            "waiting since 3 h ago, mining is paused until the pool pays",
        ),
        (
            First("confirming", NOW - 90 * 60),
            "confirming since 90 min ago, mining is paused until it arrives at the "
            "exchange",
        ),
        (First("normal", NOW - 9 * DAY), "normal, it has arrived"),
    ],
)
def test_first_payout(first, text):
    found = line("first payout", first=first_of(first))
    assert found == f"first payout of pearl at luckypool: {text}"


def test_first_payouts_of_two_addresses():
    """The market job keeps the state of an earlier address. The addresses themselves
    are not shown; the keys have a part of their hashes."""
    first = first_of(First("normal")) | {
        "pearl/luckypool/fedcba9876543210": asdict(First()),
        "pearl/other/fedcba9876543210": asdict(First()),
    }
    found = [text for text in lines(first=first) if text.startswith("first payout")]
    assert [text.partition(":")[0] for text in found] == [
        "first payout of pearl at luckypool, address hash 012345",
        "first payout of pearl at luckypool, address hash fedcba",
        "first payout of pearl at other",
    ]


def test_the_clock_was_set_back_since():
    before = "before the clock was set back"
    last = {"time": NOW + 5, "coin": "pearl", "amount": 5.02}
    assert line("last payout", last_payout=last) == f"last payout: 5.02 pearl, {before}"
    found = line("first payout", first=first_of(First("waiting", NOW + 5)))
    assert f": waiting since {before}, mining is paused" in found


def leftover(**more) -> str:
    entry = {"balance": 1.2, "expires": None, "flush": None, "text": "pearl: 1.2 left"}
    return line("pearl: ", leftovers={"pearl": entry | more})


def test_leftover_expiry():
    silent = "pearl: 1.2 left; how long it keeps them is not known"
    assert leftover() == silent
    assert leftover(expires=NOW + 5 * HOUR).endswith("; it keeps them for 5 more h")
    assert leftover(expires=NOW - 1).endswith("; its time for them is over")


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "0 s"),
        (119, "119 s"),
        (120, "2 min"),
        (7199, "119 min"),
        (7200, "2 h"),
        (2 * DAY - 1, "47 h"),
        (2 * DAY, "2 days"),
    ],
)
def test_span(seconds, text):
    assert " ".join(status.span(seconds)) == text


# read


class Files:
    """What the controller and the market job leave on an installed host."""

    def __init__(self, host):
        self.host, self.p = host, host.paths
        self.state, self.money = self.p.state / "state", self.p.state / "money"
        self.profiles = host.root / "profiles"
        (self.p.state / "enabled").touch()
        self.controller()

    def json(self, file: Path, content) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(content) + "\n")

    def controller(self, age=2, cards=None, hour=None) -> None:
        entry = {"doing": "waiting", "why": "unused", "idle_s": 1, "profile": None}
        found = {str(n): entry for n in range(4)} | (cards or {})
        hour = hour or {"hour": int(NOW), "cards": {}}
        content = {"time": NOW - age, "cards": found, "hour": hour, "journal": {}}
        self.json(self.state / "status.json", content)

    def hours(self, *rows) -> None:
        """hour of the day, card, seconds mined"""
        with (self.state / "hours.jsonl").open("a") as file:
            for hour, minor, mined in rows:
                row = {"hour": int(NOW) - 12 * HOUR + hour * HOUR, "minor": minor}
                rest = {"used_s": 0, "held_idle_s": 0, "idle_s": 0, "temp_max": None}
                row |= {"mining_s": mined, **rest, "throttle_s": 0, "starved": False}
                file.write(json.dumps(row) + "\n")

    def sample(self, hour, profile="pearl-x", since=0.0, **seen) -> None:
        row = {"time": NOW - 12 * HOUR + hour * HOUR + 60}
        row["ran"] = market.NOBODY | {"profile": profile, "since": since}
        with (self.money / "samples.jsonl").open("a") as file:
            file.write(json.dumps(row | {"coins": {"pearl": seen}}) + "\n")

    def read(self, **paths) -> dict:
        return status.read(self.host.changed(**paths), self.profiles, NOW)


@pytest.fixture
def files(host):
    return Files(host)


def test_what_the_controller_says(files):
    mining = {"doing": "mining", "why": "best", "idle_s": 9, "profile": "pearl-x"}
    files.controller(cards={"1": mining})
    data = files.read()
    assert list(data["cards"]) == [0, 1, 2, 3]
    assert data["cards"][1] | mining == data["cards"][1]
    assert data["controller"] and data["enabled"] and not data["live_test"]
    (files.p.state / "live-test").touch()
    (files.p.state / "enabled").unlink()
    assert files.read()["live_test"] and not files.read()["enabled"]


def test_the_supplies_only_while_the_controller_reads_them(files):
    file = files.state / "status.json"
    files.json(file, json.loads(file.read_text()) | {"supplies": [supply()]})
    assert files.read()["supplies"] == [supply()]
    shutil.rmtree(files.p.run)
    assert files.read()["supplies"] is None


@pytest.mark.parametrize("age, runs", [(60, True), (61, False), (-61, False)])
def test_an_old_status_does_not_count(files, age, runs):
    files.controller(age=age)
    data = files.read()
    assert data["controller"] is runs
    assert data["cards"][0]["doing"] == ("waiting" if runs else "off")
    assert data["seen_s"] == age
    if age < 0:
        text = "controller not running, last seen before the clock was set back"
        assert status.render(data).startswith(text)


def test_a_controller_that_has_just_ended(files):
    """Its last status is still fresh, but systemd has removed its runtime directory."""
    mining = {"doing": "mining", "why": "best", "idle_s": 9, "profile": "pearl-x"}
    files.controller(cards={"1": mining})
    shutil.rmtree(files.p.run)
    text = status.render(files.read()).splitlines()
    assert text[:3] == [
        "controller not running, last seen 2 s ago",
        "card 0  off",
        "card 1  off",
    ]


@pytest.mark.parametrize("events", ["populated 1", "", "populated 0"])
def test_a_miner_that_outlived_the_controller(files, events):
    """systemd can fail to end it; then the card is not simply off."""
    folder = files.host.cgroup(f"/wangcoin.slice/{miner_unit(1)}", True)
    (folder / "cgroup.events").write_text(events)
    note = "its miner has not ended, or nobody can tell"
    assert note not in status.render(files.read())
    files.controller(age=99)
    text = status.render(files.read())
    assert (f"\ncard 1  off: {note}\n" in text) == (events != "populated 0")
    assert text.count(note) == (events != "populated 0")


@pytest.mark.parametrize("content", [None, "", "[]", "{"])
def test_no_status(files, content):
    file = files.state / "status.json"
    file.unlink()
    if content is not None:
        file.write_text(content)
    data = files.read()
    assert not data["controller"] and data["seen_s"] is None
    text = status.render(data).splitlines()
    assert text[:2] == ["controller not running", "card 0  off"]


def test_a_card_that_the_controller_does_not_know(files):
    """After a boot the driver knows no UUID until something has opened the GPUs. A card
    without a UUID can still have the result of a live test."""
    files.controller(cards={"3": {"test": {"id": 1, "exit": 0}}})
    (files.p.state / "cards/4").touch()
    data = files.read()
    for minor in (3, 4):
        assert data["cards"][minor]["doing"] == "off"
        assert data["cards"][minor]["why"] == "the driver does not list it yet"


def test_registrations(files):
    files.host.cgroup("/system.slice/x.scope", True)
    files.host.hold(2)
    files.host.hold(2, "sticky", "wolf")
    files.host.hold(2, "sticky", "old", boot=EARLIER_BOOT)
    files.host.hold(2, target="/system.slice/ended.scope")
    (files.p.state / "holds/2/odd").write_text("")
    data = files.read()
    odd = "a registration that cannot be read"
    assert data["cards"][2]["notes"] == ["job in x.scope", odd, "held by wolf"]
    assert data["cards"][1]["notes"] == data["maintenance"] == []
    files.host.hold("maintenance")
    assert files.read()["maintenance"] == ["job in x.scope"]


def test_same_words_as_the_controller(files):
    """Otherwise a registration would be named twice."""
    files.host.cgroup("/system.slice/x.scope", True)
    files.host.hold(2)
    files.host.hold(2, "sticky", "wolf")
    (files.p.state / "holds/2/odd").write_text("")
    held = {str(n): holds(files.p, str(n)) for n in range(4)} | {"maintenance": []}
    facts = controller.Facts({2: False}, held, [], False, False, None, 0, "", {})
    why = controller.used_reason(2, uuid("a"), facts)
    files.controller(cards={"2": {"doing": "used", "why": why}})
    text = status.render(files.read())
    assert f"\ncard 2  used: {why}\n" in text


@pytest.mark.parametrize("runs", [True, False])
def test_gpu_error(files, runs):
    (files.state / f"gpu-error/{CARD[3]}").write_text("Xid 79\n")
    out = {"doing": "out", "why": "GPU error: Xid 79", "idle_s": 0, "profile": None}
    files.controller(age=2 if runs else 99, cards={"3": out})
    text = status.render(files.read())
    how = "GPU error: Xid 79 (to clear it: wangcoin-status --clear-error 3)"
    assert f"\ncard 3  {'out' if runs else 'off'}: {how}\n" in text


def mined(files) -> list[float]:
    return [card["mined_s"] for card in files.read()["cards"].values()]


def test_hours_mined_today(files):
    files.hours((-1, 0, 3600), (0, 0, 3000), (1, 0, 1800), (1, 2, 60))
    assert mined(files) == [4800, 0, 60, 0]
    files.hours((1, 0, 100))  # the clock was set back
    running = {"0": {"mining_s": 7.5}, "3": {"mining_s": 20}}
    files.controller(hour={"hour": int(NOW), "cards": running})
    assert mined(files) == [4907.5, 0, 60, 20]


def test_the_running_hour_counts_once_and_only_today(files):
    running = {"0": {"mining_s": 1000}}
    files.hours((11, 0, 1000))
    files.controller(hour={"hour": int(NOW) - HOUR, "cards": running})
    assert mined(files) == [1000, 0, 0, 0]  # ended just before it wrote the next status
    files.controller(age=DAY, hour={"hour": int(NOW) - DAY, "cards": running})
    assert mined(files) == [1000, 0, 0, 0]


def test_the_clock_was_set_back(files):
    """An hour can go on after a later one, and lines can be from tomorrow."""
    files.hours((11, 0, 1000), (12, 0, 100), (13, 0, 100), (25, 0, 100))
    running = {"0": {"mining_s": 180}}
    files.controller(hour={"hour": int(NOW), "cards": running})
    assert mined(files) == [1280, 0, 0, 0]
    files.controller(hour={"hour": int(NOW) + HOUR, "cards": running})
    assert mined(files) == [1100, 0, 0, 0]


def test_answers_from_the_future(files):
    """They are from before the clock was set back; the next ones follow them."""
    files.sample(9, credited=1.0, pending=0.0)
    files.sample(13, credited=2.0, pending=0.0)
    assert files.read()["unpaid"]["pearl"]["credited"] == 1.0
    files.sample(10, credited=3.0, pending=0.0)
    assert files.read()["unpaid"]["pearl"]["credited"] == 3.0


def test_today_begins_at_the_midnight_of_the_reader(files, monkeypatch):
    monkeypatch.setenv("TZ", "XYZ7")  # seven hours behind
    time.tzset()
    files.hours((6, 0, 100), (7, 0, 10), (8, 0, 1))
    assert mined(files)[0] == 11
    assert "mined since midnight XYZ:" in status.render(files.read())


def test_a_line_that_is_being_written(files):
    files.hours((3, 1, 50))
    with (files.state / "hours.jsonl").open("a") as file:
        file.write('{"hour": 18000')
    assert mined(files) == [0, 50, 0, 0]


def test_credited_rate(files):
    """Of the hours in which only the present profile ran, by the time it really mined."""
    files.json(
        files.profiles / "pearl-x/profile.json", {"name": "pearl-x", "coin": "pearl"}
    )
    files.json(
        files.state / "rates.json", {"pearl-x": {"hs": 125.0}, "other": {"hs": 1}}
    )
    files.sample(7, profile="other", hashes={"w0": 0})
    files.sample(8, hashes={"w0": 1000, "w2": 0}, credited=1, pending=1)
    files.sample(9, hashes={"w0": 361_000, "w2": 100_000}, credited=1, pending=1)
    files.sample(10, hashes={"w0": 541_000, "w2": 100_000}, credited=1, pending=1)
    files.sample(11, profile=None, hashes={"w0": 9e9}, credited=1, pending=1)
    assert [c["hs"] for c in files.read()["cards"].values()] == [None] * 4
    files.hours((8, 0, 3000), (8, 1, 0), (8, 2, 1000), (9, 0, 1500))
    data = files.read()
    assert [c["hs"] for c in data["cards"].values()] == [120.0, None, 100.0, None]
    assert (data["rated"], data["benchmark_hs"]) == ("pearl-x", 125.0)
    shutil.rmtree(files.profiles)  # it is not installed any more
    assert files.read()["cards"][0]["hs"] is None


def test_credited_rate_of_the_last_day_only(files):
    files.json(
        files.profiles / "pearl-x/profile.json", {"name": "pearl-x", "coin": "pearl"}
    )
    files.hours((-13, 0, 3600), (-12, 0, 3600), (-11, 0, 3600))
    files.hours((11, 0, 3600))  # and then the clock was set back
    counters = ((-13, 0), (-12, 1), (-11, 7201), (-10, 14_401), (11, 14_401), (12, 9e9))
    for hour, hashes in counters:
        files.sample(hour, hashes={"w0": hashes})
    assert files.read()["cards"][0]["hs"] == 2.0
    assert files.read()["benchmark_hs"] is None


def test_unpaid(files):
    assert files.read()["unpaid"] == {}
    files.sample(9, credited=1.0, pending=2.0)
    files.sample(10, credited=3.0, pending=0.5)
    files.sample(11, net_hs=1)  # the pool was silent
    found = {"pearl": {"credited": 3.0, "pending": 0.5, "age": 2 * HOUR - 60}}
    assert files.read()["unpaid"] == found


def test_nothing_unpaid_has_its_age_too(files):
    files.sample(9, credited=0, pending=0)
    text = status.render(files.read())
    assert "\nunpaid: 0 pearl (0 credited, 0 pending), 2 h ago\n" in text


def test_last_payout(files):
    rows = [
        ("2027-01-02T03:04:05Z", "pearl", "5.02", "tx1", "0.5", "2027-01-02T03:00:00Z"),
        ("2027-01-03T03:04:05Z", "pearl", "5.1", "tx2", "", ""),
    ]
    rows = [dict(zip(market.COLUMNS, row, strict=True)) for row in rows]
    (files.money / "payouts.csv").write_text(market._csv(rows))
    last = files.read()["last_payout"]
    assert last == {"time": 1_798_945_445.0, "coin": "pearl", "amount": 5.1}
    (files.money / "payouts.csv").write_text(market._csv([]))
    assert files.read()["last_payout"] is None


@pytest.mark.parametrize(
    "typed",
    [
        "yesterday,pearl,5,abc,,",
        "2026-12-20T01:02:03+00:00,pearl,five,abc,,",
        "2026-12-20T01:02:03+00:00,pearl,nan,abc,,",
        "2026-12-20T01:02:03+00:00,pearl,-5,abc,,",
        "2026-12-20T01:02:03+00:00, ,5,abc,,",
        "2026-12-20T01:02:03+00:00,pearl,5",
        '"2026-12-20T01:02:03+00:00,pearl,5,abc,,',
        "x" * 200_000,
        "",
    ],
)
def test_a_payout_line_typed_wrongly_does_not_hide_the_one_before(files, typed):
    rows = [["2026-12-19T01:02:03+00:00", "pearl", "5.5", "a1", "", ""]]
    rows = [dict(zip(market.COLUMNS, row, strict=True)) for row in rows]
    (files.money / "payouts.csv").write_text(market._csv(rows) + typed + "\n")
    assert files.read()["last_payout"]["amount"] == 5.5


def test_first_payout_and_leftovers(files):
    first = {"pearl/luckypool/ab": asdict(First("waiting", NOW - DAY, "tx", True))}
    left = {"balance": 1, "last_share": 1, "expires": None, "normal": 5, "flush": None}
    files.json(files.money / "first.json", first)
    files.json(files.money / "leftovers.json", {"pearl": left | {"text": "pearl: 1"}})
    data = files.read()
    assert data["first"] == first
    assert data["leftovers"]["pearl"]["text"] == "pearl: 1"
    text = status.render(data)
    assert "first payout of pearl at luckypool: waiting since 24 h ago, " in text
    assert "\npearl: 1; how long it keeps them is not known" in text


def test_leftover_may_be_collected_only_while_the_check_is_fresh(files):
    """Later a payout could be below what the exchange takes, and would be lost. This
    holds for programs that read --json as well."""
    text = (
        "pearl: 1.2 left; to collect them, set the payout threshold to 1.19 on its site"
    )
    left = {"balance": 1.2, "last_share": 1, "expires": None, "normal": 5, "text": text}

    def shown(until) -> tuple[dict, str]:
        flush = {"threshold": 1.19, "until": until}
        files.json(files.money / "leftovers.json", {"pearl": left | {"flush": flush}})
        data = files.read()
        return data["leftovers"]["pearl"], status.render(data)

    entry, rendered = shown(NOW + 400)
    assert entry["flush"]["threshold"] == 1.19
    assert f"\n{text} (this holds for 6 more min); how long it keeps" in rendered
    for until in (NOW, NOW - DAY, NOW + 601):  # the last: the clock was set back
        entry, rendered = shown(until)
        assert entry["flush"] is None
        assert "1.19" not in json.dumps(entry) + rendered
        assert (
            "\npearl: 1.2 coins are left at the pool; wait for the next check"
            in rendered
        )


# the command


def main(files, *argv) -> int:
    return status.main(list(argv), files.p, files.profiles)


def test_shows_the_status(files, monkeypatch, capsys):
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert main(files) == 0
    assert capsys.readouterr().out == status.render(files.read())


def test_json(files, monkeypatch, capsys):
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert main(files, "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data == json.loads(json.dumps(files.read()))
    assert data["cards"]["2"]["doing"] == "waiting"


def test_not_installed(files, capsys):
    shutil.rmtree(files.p.state / "cards")
    for argv in (
        [],
        ["--json"],
        ["--release", "2"],
        ["--clear-error", "2"],
    ):
        assert main(files, *argv) == 1
        assert capsys.readouterr() == ("", "wangcoin is not installed\n")


def left(files, where) -> list[str]:
    return sorted(os.listdir(files.p.state / f"holds/{where}"))


def test_release(files, capsys):
    files.host.cgroup("/system.slice/x.scope", True)
    for where in (1, 2, "maintenance"):
        files.host.hold(where)
        files.host.hold(where, "sticky", "wolf")
    (files.p.state / "holds/2/odd").write_text("")
    (files.p.state / "holds/2/.new").write_text("")  # somebody is registering
    assert main(files, "--release", "2") == 0
    assert left(files, 2) == [".new"]
    assert len(left(files, 1)) == len(left(files, "maintenance")) == 2
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "card 2: releases job in x.scope",
        "card 2: releases a registration that cannot be read (odd)",
        "card 2: releases held by wolf",
        "What still runs there goes on, and the card is mined on once it has been "
        "unused for ten minutes.",
    ]


def test_release_by_name(files, capsys):
    files.host.hold(2)
    files.host.hold(2, "sticky", "wolf")
    kept = files.host.hold(2, "sticky", "no-scope-81-ab12")
    # gpu-yield gives all of these the same label.
    kept.write_text(f"{BOOT}\nsticky\nno-scope-81-ab12\nno-scope\n")
    assert main(files, "--release", "2", "wolf") == 0
    assert len(left(files, 2)) == 2
    assert main(files, "--release", "2", "x.scope") == 0
    assert left(files, 2) == [kept.name]
    capsys.readouterr()
    assert main(files, "--release", "2", "no-scope") == 1  # not the name that is shown
    assert capsys.readouterr().out == "card 2 has no registration named no-scope\n"
    assert left(files, 2) == [kept.name]
    (kept.parent / "odd").write_text("")
    assert main(files, "--release", "2", "odd") == 0
    assert main(files, "--release", "2", "no-scope-81-ab12") == 0
    assert left(files, 2) == []


def test_a_job_that_ends_meanwhile(files, monkeypatch):
    hold = files.host.hold(2)

    def listed(p, where):
        found = holds(p, where)
        hold.unlink()
        return found

    monkeypatch.setattr(status, "holds", listed)
    assert main(files, "--release", "2") == 0


def test_nothing_to_release(files, capsys):
    assert main(files, "--release", "2") == 1
    assert capsys.readouterr().out == "card 2 has no registration\n"


LOCKED = "card 2: a process holds its lock"


@pytest.mark.parametrize("named", [True, False])
def test_a_held_lock_cannot_be_released(files, capsys, named):
    if named:
        files.host.hold(2, "sticky", "wolf")
    lock = files.p.state / "cards/2"
    with files.host.locked(lock, shared=True):
        assert main(files, "--release", "2") == (0 if named else 1)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == (
        f"{LOCKED}. That cannot be released: the card stays used until that process ends."
    )
    assert "ten minutes" not in "".join(out)
    main(files, "--release", "2")
    assert LOCKED not in capsys.readouterr().out


def test_the_lock_of_our_own_miner(files, capsys):
    files.host.hold(2)
    files.host.cgroup(f"/wangcoin.slice/{miner_unit(2)}", True)
    with files.host.locked(files.p.state / "cards/2"):
        assert main(files, "--release", "2") == 0
    assert LOCKED not in capsys.readouterr().out


def test_release_maintenance(files, capsys):
    files.host.hold("maintenance")
    files.host.hold(2)
    assert main(files, "--release", "maintenance") == 0
    assert left(files, "maintenance") == [] and len(left(files, 2)) == 1
    assert capsys.readouterr().out.startswith("maintenance: releases job in x.scope\n")


def test_release_never_removes_the_folder(files, capsys):
    """`holds` stands for a folder that cannot be listed with an entry of its own."""
    assert main(files, "--release", "7") == 1
    folder = files.p.state / "holds/2"
    folder.chmod(0)
    try:
        assert main(files, "--release", "2") == 1
    finally:
        folder.chmod(0o755)
    assert folder.is_dir()
    assert capsys.readouterr().err.splitlines() == [
        "the registrations of card 7 cannot be listed; is there such a card?",
        "the registrations of card 2 cannot be listed; is there such a card?",
    ]


def test_release_that_fails(files, capsys):
    hold = files.host.hold(2)
    hold.parent.chmod(0o555)
    try:
        assert main(files, "--release", "2") == 1
    finally:
        hold.parent.chmod(0o755)
    out, err = capsys.readouterr()
    assert out == "card 2: releases job in x.scope\n"
    assert "Permission denied" in err
    assert hold.exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["--release", "../2"],
        ["--release", "2/../3"],
        ["--release", "2", "wolf", "3"],
        ["--release"],
        ["--release", "all"],
        ["--clear-error", "../../enabled"],
        ["--clear-error", "maintenance"],
        ["--json", "--clear-error", "2"],
        ["2"],
        ["--free", "--json"],
        ["--free", ""],
        ["--free", "0"],
        ["--free", "GPU-"],
        ["--free", "GPU-xyz"],
        ["--free", "GPU--"],
        ["--free", "GPU-aaaaaaaaa"],
        ["--free", uuid("a").upper()],
        ["--free", f"{uuid('a')}0"],
        ["--free", uuid("a"), "2"],
        ["--free", f"{uuid('a')},{uuid('b')}"],
    ],
)
def test_wrong_usage(files, capsys, argv):
    hold = files.host.hold(2)
    with pytest.raises(SystemExit) as end:
        main(files, *argv)
    assert end.value.code == 64
    out, err = capsys.readouterr()
    assert out == "" and "usage: wangcoin-status" in err
    assert hold.exists() and (files.p.state / "enabled").exists()


def test_clear_error(files, capsys):
    for minor in (2, 3):
        (files.state / f"gpu-error/{CARD[minor]}").write_text("Xid 79\n")
    assert main(files, "--clear-error", "3") == 0
    assert os.listdir(files.state / "gpu-error") == [CARD[2]]
    assert capsys.readouterr().out == (
        "card 3: cleared Xid 79. The card is mined on once it has been unused for ten "
        "minutes.\n"
    )
    assert main(files, "--clear-error", "3") == 1
    assert capsys.readouterr().out == "card 3 has no GPU error\n"
    assert main(files, "--clear-error", "9") == 1
    assert "lists no card 9" in capsys.readouterr().out


@pytest.mark.parametrize("letter", ["e", "1"])  # eight digits are no number
@pytest.mark.parametrize("form", ["{}", "GPU-{}"])
def test_clear_the_error_of_a_card_by_its_uuid(files, capsys, form, letter):
    """Also of one that the driver does not list any more."""
    for name in (CARD[2], uuid(letter)):
        (files.state / f"gpu-error/{name}").write_text("Xid 79\n")
    assert main(files, "--clear-error", form.format(letter * 8)) == 0
    assert "cleared Xid 79" in capsys.readouterr().out
    assert os.listdir(files.state / "gpu-error") == [CARD[2]]
    assert main(files, "--clear-error", form.format(letter * 8)) == 1
    assert main(files, "--clear-error", form.format(CARD[2][4:12])) == 0


def test_clear_the_error_of_one_of_two_cards_that_begin_alike(files, capsys):
    """The other one, without an error, is listed by the driver."""
    (files.state / f"gpu-error/{CARD[2][:-1]}1").write_text("Xid 79\n")
    assert main(files, "--clear-error", CARD[2][4:12]) == 1
    assert "more than one UUID" in capsys.readouterr().out
    assert len(os.listdir(files.state / "gpu-error")) == 1


@pytest.mark.parametrize("card", ["", "x", "1234567x", "*", "GPU-", "GPU-1234", "../x"])
def test_clear_the_error_of_no_card(files, card):
    with pytest.raises(SystemExit) as end:
        main(files, "--clear-error", card)
    assert end.value.code == 64


@pytest.mark.parametrize("installed", [True, False])
def test_program_finds_its_package(tmp_path, installed):
    program = SRC / "bin/wangcoin-status"
    if installed:
        opt, link = tmp_path / "opt/wangcoin", tmp_path / "wangcoin-status"
        (opt / "bin").mkdir(parents=True)
        skip = shutil.ignore_patterns("__pycache__")
        shutil.copytree(SRC / "wangcoin", opt / "lib/wangcoin", ignore=skip)
        link.symlink_to(shutil.copy(program, opt / "bin"))
        program = link
    done = subprocess.run([program, "--help"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage: wangcoin-status ")
    # `sudo wangcoin-status` must not leave files that `install.py check` reports.
    assert not list(tmp_path.rglob("__pycache__"))


# --free

CARD = [uuid(letter) for letter in "cdab"]  # by number
SAMPLER = """\
import json, pathlib, sys, time
(state,) = sys.argv[1:]
root = pathlib.Path(state).parent
with (root / "sampled").open("a") as log:
    log.write("x")
told = json.loads((root / "sampler.json").read_text())
for file, text in told["names"].items():
    pathlib.Path(file).write_text(text)
time.sleep(told["sleeps"])
print(told["says"])
sys.exit(told["status"])
"""


class Free:
    """A host on which nothing uses a card. The controller is there, unless ended()."""

    def __init__(self, files, monkeypatch, capsys):
        self.files, self.host, self.capsys = files, files.host, capsys
        # the locks as the kernel lists them: nothing here takes one to look
        self.p = files.host.changed(locks=Path("/proc/locks"))
        self.settings = files.host.root / "host.json"
        self.settings.write_text(
            json.dumps({"claims": str(files.host.root / "claims")})
        )
        self.controller()
        self.sampler()
        sampler = files.host.root / "sampler.py"
        sampler.write_text(SAMPLER)
        monkeypatch.setattr(status, "SAMPLER", sampler)
        monkeypatch.setattr(status, "RETRY_S", 0.3)
        monkeypatch.setattr(time, "time", lambda: NOW)

    def controller(self, age=2, known=range(4), **used) -> None:
        """What it said `age` seconds ago; who uses card 2: `n2="..."`."""
        self.files.controller(age)
        file = self.files.state / "status.json"
        found = {CARD[n]: used.get(f"n{n}") for n in known}
        self.files.json(file, json.loads(file.read_text()) | {"used": found})

    def ended(self) -> None:
        shutil.rmtree(self.p.run)

    def sampler(self, pids=(), why="", status=0, sleeps=0, names=(), says=None) -> None:
        """What the next samples find: `pids` on card 2."""
        gpus = {name: {"pids": list(pids) if name == CARD[2] else []} for name in CARD}
        out = {"ok": False, "why": why} if why else {"ok": True, "gpus": gpus}
        out = json.dumps(out) if says is None else says
        told = {"says": out, "status": status, "sleeps": sleeps, "names": dict(names)}
        (self.host.root / "sampler.json").write_text(json.dumps(told))

    def sampled(self) -> int:
        log = self.host.root / "sampled"
        return len(log.read_text()) if log.exists() else 0

    def miner(self, minor, populated=True) -> Path:
        return self.host.cgroup(f"/wangcoin.slice/{miner_unit(minor)}", populated)

    def ask(self, *words) -> tuple[int, list[str], list[str]]:
        argv = ["--free", *words] if words else ["--list-free"]
        code = status.main(argv, self.p, self.files.profiles, self.settings)
        out, err = self.capsys.readouterr()
        return code, out.splitlines(), err.splitlines()

    def cards(self) -> list[int]:
        """The numbers of the free cards. Both ways to ask have to agree."""
        code, names, err = self.ask()
        assert code == (0 if names else 1) and err == []
        for name in CARD:
            code, out, err = self.ask(name)
            assert out == [] and (code, len(err)) == (
                (0, 0) if name in names else (1, 1)
            )
        return [CARD.index(name) for name in names]

    def why(self, minor) -> str:
        """The reason why a card is not free."""
        code, out, (line,) = self.ask(CARD[minor])
        assert (code, out) == (1, []) and line.startswith(
            f"card {minor} ({CARD[minor]}): "
        )
        return line.partition("): ")[2]


@pytest.fixture
def ask(files, monkeypatch, capsys):
    return Free(files, monkeypatch, capsys)


@pytest.fixture(params=["controller", "alone"])
def both(ask, request):
    """With the controller's help and without it."""
    if request.param == "alone":
        ask.ended()
    return ask


def test_free_beside_miners(ask):
    """Mined on, waiting for its ten minutes, or out after a GPU error: only miners care."""
    ask.miner(0)
    (ask.files.state / f"gpu-error/{CARD[3]}").write_text("Xid 79\n")
    ask.controller(n2="process 71 uses it")
    with ask.host.locked(ask.p.state / "cards/0"):  # as its miner does
        assert ask.cards() == [0, 1, 3]
    assert ask.why(2) == "process 71 uses it"
    assert ask.sampled() == 0


def test_free_none(both):
    both.host.hold("maintenance", "sticky", "x")
    assert both.ask() == (1, [], [])
    assert "maintenance" in both.why(1)


def test_free_all_that_are_named(ask):
    ask.controller(n1="process 71 uses it")
    assert ask.ask(CARD[0], CARD[2], CARD[3], CARD[0]) == (0, [], [])
    ask.host.hold(3, "sticky", "wolf")
    code, out, err = ask.ask(*CARD)
    assert (code, out) == (1, [])
    assert err == [
        f"card 1 ({CARD[1]}): process 71 uses it",
        f"card 3 ({CARD[3]}): held by wolf",
    ]
    assert ask.ask(CARD[1], CARD[1][:12]) == (1, [], err[:1])
    assert ask.ask(CARD[1], "--free", CARD[0]) == (1, [], err[:1])


def test_free_by_the_beginning_of_a_uuid(ask):
    """As CUDA_VISIBLE_DEVICES takes them."""
    ask.host.hold(2, "sticky", "wolf")
    short = CARD[2][:8]
    assert ask.ask(CARD[1][:5]) == (0, [], [])
    assert ask.ask(short, CARD[1][:5]) == (1, [], [f"card 2 ({short}): held by wolf"])
    other = f"{CARD[2][:-1]}1"  # and now two cards begin like that
    ask.host.gpu("0000:c1:00", other, 4)
    code, out, (line,) = ask.ask(short)
    assert (code, out) == (64, []) and short in line and "more than one card" in line
    assert ask.ask(CARD[2])[0] == 1


def test_free_a_card_that_is_not_there(both):
    missing = uuid("f")
    code, out, err = both.ask(CARD[1], missing)
    assert (code, out) == (1, []) and err == [
        f"{missing}: the driver lists no such card"
    ]
    both.host.hold(1, "sticky", "wolf")
    code, out, err = both.ask(missing, CARD[1])
    assert (code, out, len(err)) == (1, [], 2)


def test_free_not_with_a_registration(both):
    """At once, and not only when the controller has seen it."""
    both.host.cgroup("/system.slice/x.scope", True)
    both.host.hold(1)
    both.host.hold(2, target="/system.slice/ended.scope")
    both.host.hold(3, "sticky", "old", boot=EARLIER_BOOT)
    assert both.cards() == [0, 2, 3]
    assert both.why(1) == "job in x.scope"
    (both.p.state / "holds/0/odd").write_text("")
    both.host.cgroup("/system.slice/x.scope", False)
    assert both.cards() == [1, 2, 3]
    folder = both.p.state / "holds/3"
    folder.chmod(0)
    try:
        assert both.cards() == [1, 2]
    finally:
        folder.chmod(0o755)
    assert len(os.listdir(both.p.state / "holds/2")) == 1  # it does not tidy up


def test_free_not_while_a_job_holds_the_lock(both):
    lock = both.p.state / "cards/1"
    with both.host.locked(lock, shared=True):
        assert both.cards() == [0, 2, 3]
        assert both.why(1) == "a job holds its lock"
    with both.host.locked(lock):  # the installer, since no miner is there
        assert both.cards() == [0, 2, 3]
    assert both.cards() == [0, 1, 2, 3]


def test_free_during_a_pause(both, monkeypatch):
    """It keeps miners away, and nobody else."""
    pause = "/user.slice/app.slice/wangcoin-pause-a.17.service"
    both.host.cgroup(pause, True)
    for card in (1, 2):
        both.host.hold(card, target=pause)
    with both.host.locked(both.p.state / "cards/1", shared=True):
        assert both.cards() == [0, 2, 3]
        monkeypatch.setattr(status, "nobodys_lock", lambda p, minor, own: minor == 1)
        assert both.cards() == [0, 1, 2, 3]
        both.host.cgroup("/system.slice/x.scope", True)
        both.host.hold(1)
        assert both.cards() == [0, 2, 3]
        assert both.why(1) == "job in x.scope"


def test_free_for_the_job_that_asks(both, monkeypatch):
    """What it has reserved for itself does not keep it away."""
    own, other = (f"/user.slice/gpu-yield-{n}-ab.scope" for n in (1, 2))
    monkeypatch.setattr(
        status, "own_jobs", lambda p, found: {own} & {x.target for x in found}
    )
    for scope in (own, other):
        both.host.cgroup(scope, True)
    both.host.hold(1, target=own)
    both.host.hold(2, target=other)
    lock = both.p.state / "cards/1"
    monkeypatch.setattr(
        status, "nobodys_lock", lambda p, minor, mine: (minor, mine) == (1, {own})
    )
    with both.host.locked(lock, shared=True):
        assert both.cards() == [0, 1, 3]


def test_free_not_with_a_miner_that_nobody_can_judge(both):
    events = both.miner(1) / "cgroup.events"
    events.write_text("")
    assert both.cards() == [0, 2, 3]
    assert "nobody can tell" in both.why(1)


def test_free_not_with_a_claim(both):
    folder = both.host.root / "claims"
    folder.mkdir()
    (folder / "old").write_text(f"{EARLIER_BOOT}\n")
    assert both.cards() == [0, 1, 2, 3]
    (folder / "wolf").write_text(f"{BOOT}\n")
    assert both.cards() == []  # it has yet to say which cards it takes
    assert "wolf" in both.why(0)
    both.host.hold(3, "sticky", "wolf")
    both.host.hold(1, "sticky", "wolf")
    assert both.cards() == [0, 2]
    (folder / "other").write_text(f"{BOOT}\n")
    assert both.cards() == [] and both.why(0) == "GPU claim other"


def test_free_not_during_maintenance(both):
    both.host.hold("maintenance", "sticky", "x")
    assert both.cards() == [] and both.why(0) == "maintenance"


def test_free_not_while_maintenance_holds_the_sampler(both):
    """It may have done so only a moment ago."""
    with both.host.locked(both.p.state / "sampler", shared=True):
        assert both.cards() == []
        assert both.why(0) == "maintenance holds the sampler"


def test_free_while_the_controller_takes_a_sample(ask):
    with ask.host.locked(ask.p.state / "sampler"):
        assert ask.cards() == [0, 1, 2, 3]


def test_free_not_while_packages_are_installed(both):
    with (both.p.dpkg / "lock").open("w") as file:
        fcntl.lockf(file, fcntl.LOCK_EX)
        assert both.cards() == []
        assert both.why(3) == "packages are being installed"
    assert both.cards() == [0, 1, 2, 3]


def test_free_not_without_a_lock_file(both):
    """Then wangcoin does not know who uses the card."""
    (both.p.state / "cards/3").unlink()
    assert both.cards() == [0, 1, 2] and "install.py update" in both.why(3)


def test_free_not_what_the_controller_does_not_know(ask):
    ask.controller(known=range(3))
    assert ask.cards() == [0, 1, 2]
    assert ask.why(3) == "the controller does not know it yet"
    ask.files.controller()  # it says nothing about any card
    assert ask.cards() == []


def test_free_while_somebody_else_asks(ask, monkeypatch):
    """Both need the lock of the sampler, which maintenance holds shared."""
    ask.ended()
    ask.sampler(why="maintenance", status=3)
    real, asked = status._sample, []

    def sample(p):
        asked.append(p)
        if len(asked) % 3 == 0:
            ask.sampler()
        found = real(p)
        ask.sampler(why="maintenance", status=3)
        return found

    monkeypatch.setattr(status, "RETRY_S", 5)
    monkeypatch.setattr(status, "_sample", sample)
    assert ask.ask() == (0, CARD, []) and len(asked) == 3
    with ask.host.locked(ask.p.state / "sampler", shared=True):
        assert ask.why(0) == "maintenance holds the sampler" and len(asked) == 4


def test_free_after_an_uninstallation_that_did_not_finish(ask):
    """GPU jobs run then, and look for a card."""
    ask.ended()
    kept = ask.p.state.with_name(f"{ask.p.state.name}.kept")
    ask.p.state.rename(kept)
    ask.sampler(pids=[4711])
    assert ask.ask() == (0, [CARD[0], CARD[1], CARD[3]], [])
    assert ask.ask(CARD[1]) == (0, [], []) and ask.ask(CARD[2])[0] == 1
    ask.miner(0, False)  # as long as nobody has shown that there are no miners
    assert ask.ask(CARD[1])[0] == 1
    shutil.rmtree(ask.p.cgroup / "wangcoin.slice")
    shutil.rmtree(kept / "cards")
    assert ask.ask(CARD[1]) == (69, [], ["wangcoin is not installed"])
    assert ask.ask()[0] == 69


@pytest.mark.parametrize("space", ["pid", "cgroup"])
def test_free_not_where_it_cannot_see_the_host(both, monkeypatch, space):
    monkeypatch.setitem(status.HOST, space, 1)
    code, out, (line,) = both.ask(CARD[1])
    assert (code, out) == (1, []) and "in a container" in line
    shutil.rmtree(both.p.state)  # nor whether it is installed
    assert both.ask(CARD[1])[0] == 1


def test_free_needs_a_card(ask, capsys):
    """`--free $CARD` with a variable that is not set."""
    with pytest.raises(SystemExit) as end:
        status.main(["--free"], ask.p, ask.files.profiles, ask.settings)
    assert end.value.code == 64


@pytest.mark.parametrize("age", [21, -21, None])
def test_free_not_while_the_controller_starts_or_hangs(ask, age):
    """It would take the lock of our sampler for maintenance and stop all miners."""
    ask.controller(age or 0)
    if age is None:
        (ask.files.state / "status.json").write_text("{")
    assert ask.cards() == [] and ask.sampled() == 0
    assert ask.why(0) == "no GPU sample: the controller does not answer"


def test_free_without_the_controller(ask):
    """It does not ask what that said last."""
    ask.controller(n0="process 1 uses it")
    (ask.files.state / "status.json").chmod(0)
    ask.ended()
    ask.sampler(pids=[4711])
    code, names, _ = ask.ask()
    assert (code, names, ask.sampled()) == (0, [CARD[0], CARD[1], CARD[3]], 1)
    assert ask.why(2) == "process 4711 uses it"


def test_free_not_beside_a_miner_that_outlived_the_controller(ask):
    """gpu-job would not get the card."""
    ask.miner(2)
    assert ask.cards() == [0, 1, 2, 3]
    ask.ended()
    assert ask.cards() == [0, 1, 3] and "has not ended" in ask.why(2)


@pytest.mark.parametrize(
    "given, reason",
    [
        ({"why": "maintenance", "status": 3}, "maintenance holds the sampler"),
        ({"why": "nvml: x", "status": 3}, "no GPU sample: nvml: x"),
        ({"status": 1}, "no GPU sample: the sampler gave no answer"),
        ({"says": ""}, "no GPU sample: the sampler gave no answer"),
        ({"says": "[]"}, "no GPU sample: the sampler gave no answer"),
        ({"says": "{}"}, "no GPU sample: the sampler gave no answer"),
        ({"says": '{"ok": true}'}, "no GPU sample: the sampler gave no answer"),
        ({"says": '{"ok": false, "why": null}'}, "no GPU sample: None"),
        ({"says": '{"ok": true, "gpus": {}}'}, "the driver does not list it"),
    ],
)
def test_free_not_without_a_sample(ask, given, reason):
    ask.ended()
    ask.sampler(**given)
    assert ask.cards() == [] and ask.why(0) == reason


def test_free_with_a_sampler_that_hangs(ask, monkeypatch):
    monkeypatch.setattr(status, "SAMPLER_S", 0.2)
    ask.ended()
    ask.sampler(sleeps=30)
    begin = time.monotonic()
    assert ask.why(0) == "no GPU sample: the sampler gave no answer"
    assert time.monotonic() - begin < 3


def test_free_after_a_boot(ask):
    """The driver knows no UUID until something, here the sampler, has opened the GPUs."""
    ask.ended()
    texts = {str(file): file.read_text() for file in ask.p.gpus.glob("*/information")}
    for file, text in texts.items():
        Path(file).write_text(text.replace("GPU UUID: \t GPU-", "GPU UUID: \t GPU-?"))
    ask.sampler(names=texts)
    assert ask.cards() == [0, 1, 2, 3]


def test_free_with_the_real_sampler(ask, monkeypatch, tmp_path):
    """It stops at the lock, before it has opened a GPU, and leaves nothing among the
    installed files, not even if root runs it."""
    lib = tmp_path / "lib/wangcoin"
    shutil.copytree(SRC / "wangcoin", lib, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(status, "SAMPLER", lib / controller.SAMPLER.name)
    ask.ended()
    with ask.host.locked(ask.p.state / "sampler"):
        assert ask.why(0) == "maintenance holds the sampler"
    assert not list(tmp_path.rglob("__pycache__"))


def test_free_leaves_no_trace(both):
    both.host.hold(2, target="/system.slice/ended.scope")

    def found() -> dict:
        files = sorted(both.p.state.rglob("*"))
        return {file: (file.stat().st_mtime_ns, file.stat().st_mode) for file in files}

    before = found()
    assert both.cards() == [0, 1, 2, 3]
    assert found() == before
    for minor in range(4):
        assert controller.lock_is_free(both.p.state / f"cards/{minor}")
    assert controller.lock_is_free(both.p.state / "sampler")
    assert not list(both.host.root.rglob("__pycache__"))


def test_free_takes_no_lock(both, monkeypatch):
    """Not even for a moment: a miner about to start would be refused, and a card would
    wait ten more minutes."""

    def flock(*_):
        raise AssertionError("it takes a lock")

    monkeypatch.setattr(fcntl, "flock", flock)
    assert both.ask()[0] == 0


@pytest.mark.parametrize(
    "content",
    [None, b"{", b"\xff", b"{}", b"[]", b"1", b'{"claims": 1}', b'{"claims": "x"}']
    + [b'{"claims": "/x\\u0000"}', b'{"claims": "/x\\ud800"}'],
)
def test_free_when_something_cannot_be_read(both, content):
    both.settings.unlink()
    if content:
        both.settings.write_bytes(content)
    for words in ([], [CARD[0]]):
        code, out, (line,) = both.ask(*words)
        assert (code, out) == (1, []) and line.startswith("wangcoin-status: ")


def test_free_is_explained(files, capsys):
    with pytest.raises(SystemExit):
        main(files, "--help")
    text = " ".join(capsys.readouterr().out.split())
    assert (
        "--free UUID [UUID ...]" in text
        and "--list-free" in text
        and "apart from miners" in text
    )


# wangcoin-start and wangcoin-stop

SUDO = """\
#!/bin/sh
echo "$*" >>"$LOG"
case $1 in
rm | touch | test) [ -z "$NO_FILES" ] && "$@" ;;
systemctl) sh -c "$SYSTEMCTL" ;;
esac
"""
SLEEP = """\
#!/bin/sh
echo "$*" >>"$SLEPT"
sh -c "$SLEEP"
"""


class Switch:
    """Runs a copy of one of the two with its paths below `root`, a fake sudo and a sleep
    that takes no time."""

    def __init__(self, root: Path):
        self.root, self.log = root / "root", root / "log"
        self.slept = root / "slept"
        self.enabled = self.root / "var/lib/wangcoin/enabled"
        self.cgroup = self.root / "sys/fs/cgroup"
        self.enabled.parent.mkdir(parents=True)
        self.cgroup.mkdir(parents=True)
        (self.cgroup / "cgroup.controllers").touch()
        (self.root / "opt").mkdir()
        self.rule = self.root / "etc/polkit-1/rules.d/49-wangcoin.rules"
        self.rule.parent.mkdir(parents=True)
        self.rule.touch()
        for name, text in (("sudo", SUDO), ("sleep", SLEEP)):
            (root / name).write_text(text)
            (root / name).chmod(0o755)

    def waited(self) -> float:
        """The seconds it has slept for."""
        if not self.slept.exists():
            return 0
        return sum(float(line) for line in self.slept.read_text().splitlines())

    def miners(self, events: str | None) -> Path:
        folder = self.cgroup / "wangcoin.slice"
        folder.mkdir(exist_ok=True)
        if events is not None:
            (folder / "cgroup.events").write_text(f"{events}\nfrozen 0\n")
        return folder

    def run(
        self, name: str, systemctl=":", no_files="", sleep=":"
    ) -> tuple[int, str, list[str]]:
        text = (SRC / "bin" / name).read_text()
        for path in ("/var/lib/", "/sys/fs/", "/opt", "/etc/polkit-1/"):
            text = text.replace(path, f"{self.root}{path}")
        (self.root / name).write_text(text)
        own = {"LOG": str(self.log), "SYSTEMCTL": systemctl, "NO_FILES": no_files}
        own |= {"SLEPT": str(self.slept), "SLEEP": sleep}
        path = f"{self.log.parent}:/usr/bin:/bin"
        done = subprocess.run(
            ["/bin/sh", self.root / name],
            capture_output=True,
            text=True,
            env=own | {"PATH": path},
            cwd=self.root,
            timeout=30,
        )
        log = self.log.read_text() if self.log.exists() else ""
        log = log.replace(str(self.root), "").splitlines()
        return done.returncode, done.stdout + done.stderr, log


@pytest.fixture
def switch(tmp_path):
    return Switch(tmp_path)


STOPS = [
    "rm -f /var/lib/wangcoin/enabled",
    "systemctl stop wangcoin.service wangcoin-miner@*.service",
]


@pytest.mark.parametrize("events", ["populated 0", None])
def test_stop(switch, events):
    switch.enabled.touch()
    if events:
        switch.miners(events)
    (switch.root / miner_unit(0)).touch()  # the shell must not expand the *
    status, text, log = switch.run("wangcoin-stop")
    assert (status, log) == (0, STOPS)
    assert text == "mining is switched off, and every miner has ended\n"
    assert not switch.enabled.exists() and switch.waited() == 0


def test_stop_looks_after_systemctl_has_ended(switch):
    folder = switch.miners("populated 1")
    status, text, _ = switch.run("wangcoin-stop", systemctl=f"rm -r {folder}")
    assert (status, text) == (0, "mining is switched off, and every miner has ended\n")


@pytest.mark.parametrize("gone", [True, False])
def test_stop_waits_for_a_miner_that_is_ending(switch, gone):
    """systemd calls a killed miner stopped seconds before the driver has let it go."""
    folder = switch.miners("populated 1")
    last = f"rm -r {folder}" if gone else f"echo populated 0 >{folder}/cgroup.events"
    third = f'[ "$(wc -l <"$SLEPT")" -lt 3 ] || {last}'
    status, text, log = switch.run("wangcoin-stop", sleep=third)
    assert (status, log) == (0, STOPS)
    assert text == "mining is switched off, and every miner has ended\n"
    assert len(switch.slept.read_text().splitlines()) == 3


@pytest.mark.parametrize("events", ["populated 1", "", None])
def test_stop_with_a_miner_left(switch, events):
    """A miner that does not end. None: the cgroup is there, but tells nothing."""
    switch.miners(events)
    status, text, log = switch.run("wangcoin-stop")
    assert (status, log) == (1, STOPS) and switch.waited() == 10
    assert text == (
        "mining is switched off, but a miner has not ended, or nobody can tell: "
        "systemctl status wangcoin.slice\n"
    )


def test_stop_without_a_cgroup_tree(switch):
    (switch.cgroup / "cgroup.controllers").unlink()
    status, text, _ = switch.run("wangcoin-stop")
    assert status == 1 and "nobody can tell" in text


def test_stop_that_cannot_switch_off(switch):
    """It still stops what runs, but says that this does not last."""
    switch.enabled.touch()
    status, text, log = switch.run("wangcoin-stop", no_files="yes")
    assert (status, log) == (1, STOPS)
    assert "mining is still switched on" in text and "ended" not in text


def test_stop_when_systemctl_fails(switch):
    status, text, _ = switch.run("wangcoin-stop", systemctl="echo why >&2; exit 5")
    assert status == 1
    assert "why" in text and "systemctl could not stop everything" in text


def test_start(switch):
    status, text, log = switch.run("wangcoin-start")
    assert status == 0 and switch.enabled.exists()
    assert log == [
        "test -e /etc/polkit-1/rules.d/49-wangcoin.rules",
        "touch /var/lib/wangcoin/enabled",
        "systemctl enable --now wangcoin.service wangcoin-market.timer",
    ]
    assert text.startswith("mining is switched on")


def test_start_beside_the_installer(switch):
    folder = os.open(switch.root / "opt", os.O_RDONLY)
    fcntl.flock(folder, fcntl.LOCK_EX)
    status, text, log = switch.run("wangcoin-start")
    os.close(folder)
    assert (status, log) == (1, []) and "install.py is running" in text
    assert not switch.enabled.exists()


@pytest.mark.parametrize("left", ["untried", "updating"])
def test_start_of_an_unfinished_installation(switch, left):
    switch.enabled.with_name(left).touch()
    status, text, log = switch.run("wangcoin-start")
    assert (status, log) == (1, []) and "not finished" in text
    assert not switch.enabled.exists()


def test_start_without_leave_to_start_miners(switch):
    switch.rule.unlink()
    status, text, log = switch.run("wangcoin-start")
    assert status == 1 and "49-wangcoin.rules is missing" in text and len(log) == 1
    assert not switch.enabled.exists()


def test_start_that_fails(switch):
    status, text, log = switch.run("wangcoin-start", systemctl="exit 1")
    assert status != 0 and "switched on" not in text and len(log) == 3
    switch.enabled.unlink()
    shutil.rmtree(switch.enabled.parent)  # not installed
    status, text, log = switch.run("wangcoin-start")
    assert status != 0 and "switched on" not in text and len(log) == 5


def test_commands_can_be_run():
    for name in ("wangcoin-start", "wangcoin-status", "wangcoin-stop"):
        assert (SRC / "bin" / name).stat().st_mode & 0o111 == 0o111
