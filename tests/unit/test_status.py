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
    silent = "pearl: 1.2 left; it does not say how long it keeps them"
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
    (files.state / "gpu-error/3").write_text("Xid 79\n")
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
    assert "\npearl: 1; it does not say" in text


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
    assert f"\n{text} (this holds for 6 more min); it does not say" in rendered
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
    for argv in ([], ["--json"], ["--release", "2"], ["--clear-error", "2"]):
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
    ],
)
def test_wrong_usage(files, capsys, argv):
    hold = files.host.hold(2)
    with pytest.raises(SystemExit) as end:
        main(files, *argv)
    assert end.value.code == 2
    assert hold.exists() and (files.p.state / "enabled").exists()


def test_clear_error(files, capsys):
    for minor in (2, 3):
        (files.state / f"gpu-error/{minor}").write_text("Xid 79\n")
    assert main(files, "--clear-error", "3") == 0
    assert os.listdir(files.state / "gpu-error") == ["2"]
    assert capsys.readouterr().out == (
        "card 3: cleared Xid 79. The card is mined on once it has been unused for ten "
        "minutes.\n"
    )
    assert main(files, "--clear-error", "3") == 1
    assert capsys.readouterr().out == "card 3 has no GPU error\n"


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


# wangcoin-start and wangcoin-stop

SUDO = """\
#!/bin/sh
echo "$*" >>"$LOG"
case $1 in
rm | touch) [ -z "$NO_FILES" ] && "$@" ;;
systemctl) sh -c "$SYSTEMCTL" ;;
esac
"""


class Switch:
    """Runs a copy of one of the two with its paths below `root` and a fake sudo."""

    def __init__(self, root: Path):
        self.root, self.log = root / "root", root / "log"
        self.enabled = self.root / "var/lib/wangcoin/enabled"
        self.cgroup = self.root / "sys/fs/cgroup"
        self.enabled.parent.mkdir(parents=True)
        self.cgroup.mkdir(parents=True)
        (self.cgroup / "cgroup.controllers").touch()
        (self.root / "opt").mkdir()
        (root / "sudo").write_text(SUDO)
        (root / "sudo").chmod(0o755)

    def miners(self, events: str | None) -> Path:
        folder = self.cgroup / "wangcoin.slice"
        folder.mkdir(exist_ok=True)
        if events is not None:
            (folder / "cgroup.events").write_text(f"{events}\nfrozen 0\n")
        return folder

    def run(self, name: str, systemctl=":", no_files="") -> tuple[int, str, list[str]]:
        text = (SRC / "bin" / name).read_text()
        for path in ("/var/lib/", "/sys/fs/", "/opt"):
            text = text.replace(path, f"{self.root}{path}")
        (self.root / name).write_text(text)
        own = {"LOG": str(self.log), "SYSTEMCTL": systemctl, "NO_FILES": no_files}
        path = f"{self.log.parent}:/usr/bin:/bin"
        done = subprocess.run(
            ["/bin/sh", self.root / name],
            capture_output=True,
            text=True,
            env=own | {"PATH": path},
            cwd=self.root,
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
    assert not switch.enabled.exists()


def test_stop_looks_after_systemctl_has_ended(switch):
    folder = switch.miners("populated 1")
    status, text, _ = switch.run("wangcoin-stop", systemctl=f"rm -r {folder}")
    assert (status, text) == (0, "mining is switched off, and every miner has ended\n")


@pytest.mark.parametrize("events", ["populated 1", "", None])
def test_stop_with_a_miner_left(switch, events):
    """systemd can call a unit stopped that still has a process. None: the cgroup is
    there, but tells nothing."""
    switch.miners(events)
    status, text, log = switch.run("wangcoin-stop")
    assert (status, log) == (1, STOPS)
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


def test_start_that_fails(switch):
    status, text, log = switch.run("wangcoin-start", systemctl="exit 1")
    assert status != 0 and "switched on" not in text and len(log) == 2
    switch.enabled.unlink()
    shutil.rmtree(switch.enabled.parent)  # not installed
    status, text, log = switch.run("wangcoin-start")
    assert status != 0 and "switched on" not in text and len(log) == 3


def test_commands_can_be_run():
    for name in ("wangcoin-start", "wangcoin-status", "wangcoin-stop"):
        assert (SRC / "bin" / name).stat().st_mode & 0o111 == 0o111
