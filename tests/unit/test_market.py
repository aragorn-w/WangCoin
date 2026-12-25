"""`World` is a pool, an exchange, a controller with four cards and a clock."""

import csv
import json
import math
import threading
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from wangcoin import market, sources
from wangcoin.controller import read_decision
from wangcoin.market import (
    Work,
    blank,
    decide,
    eligible,
    first_key,
    pick,
    run,
    score,
    work,
)
from wangcoin.payout import FRESH_S, First
from wangcoin.sources import Account, Missing, Payment, Pool, Worker

HOUR, DAY = 3600, 86400
NOON = 1_800_000_000  # a whole hour
START = NOON + 120
HS = 125e12  # what the benchmark says of one card
ADDRESS = "prl1testaddress"
KRAKEN_PAGE = "https://support.kraken.com/articles/201351896"
RECORD = {
    "address": ADDRESS,
    "deposit_page_network": "Pearl",
    "deposit_page_memo": "none shown",
    "deposit_page_minimum": 3,
    "deposit_page_fee": 0,
    "deposit_page_checked": "2026-12-21",
    "checksum_ok": True,
    "accepts_mining_payouts": True,
    "accepts_source": KRAKEN_PAGE,
}


def make(name, coin="pearl", after_fork=False) -> dict:
    asset = coin.upper()
    return {
        "name": name,
        "coin": coin,
        "pool": "luckypool",
        "runs_after_fork": after_fork,
        "exchange": {
            "asset": asset,
            "network": coin.capitalize(),
            "pair": f"{asset}USD",
            "status": f"{coin.capitalize()} ({asset})",
            "second": f"{asset}-USD",
            "sell_fee": 0.008,
        },
    }


KRIG = make("pearl-krig")
ONE = make("pearl-one")
OPAL = make("opal-x", "opal")


class World:
    """Runs `decide` on a schedule, with miners that do what it decides."""

    def __init__(self, *profiles, normal=True):
        self.now = NOON
        self.profiles = list(profiles or (KRIG,))
        self.coins = {p["coin"] for p in self.profiles}
        self.rates = {p["name"]: {"hs": HS} for p in self.profiles}
        self.bench = []
        self.memory = blank()
        self.answers = {"rankings": {"a": {"pearl": 2.0}, "b": {"pearl": 2.0}}}
        self.key = True
        self.threshold = 5.0
        self.known = True  # whether the pool knows the address
        self.credited, self.pending = 1.0, 0.0
        self.earning = "credited"  # or "pending", or None
        self.blocks = True  # whether the pool finds any
        self.payments = []
        self.accepted = self.rejected = 0
        self.extra_workers = {}
        self.others = {}  # accounts at other pools
        for coin in self.coins:
            self.good(coin)
            if normal:
                self.first(coin, "normal")
        self.down = set()  # sources that do not answer; "*" is all of them
        self.read = {}  # the last good answers and when they came
        self.cards = [0, 1, 2, 3]
        self.used = {}  # card -> "used" or "out"
        self.quality = dict.fromkeys(self.cards, 1.0)
        self.hashes = dict.fromkeys(self.cards, 0.0)
        self.last_share = dict.fromkeys(self.cards, 0.0)
        self.starved = False
        self.hour = dict.fromkeys(self.cards, 0.0)
        self.hours = []
        self.decision = None
        self.sent = {}  # alert key -> when the controller sent it last
        self.alerts = []
        self.uuids = {}  # as status.json has them, if it does

    def good(self, coin):
        self.answers |= {
            f"{coin}/record": RECORD | {"deposit_page_network": coin.capitalize()},
            f"{coin}/pool": Pool(0.01, 0.0, 5.0, 1e20, 190.0, 2078.0, 0, [], 160_000),
            f"{coin}/bid": 1.5,
            f"{coin}/second": 1.51,
            f"{coin}/sells": True,
            f"{coin}/deposits": True,
            f"{coin}/depth": 1e6,
            f"{coin}/minimum": 3.0,
            f"{coin}/address": True,
            f"{coin}/arrived": {},
            f"{coin}/fork": None,
        }

    def first(self, coin, state, **more):
        profile = next(p for p in self.profiles if p["coin"] == coin)
        first = First(state, self.now, seen=True, **more)
        self.memory["first"][first_key(profile, ADDRESS)] = asdict(first)

    def state(self) -> str:
        return self.state_of(ADDRESS)

    def state_of(self, address) -> str:
        return self.memory["first"][first_key(self.profiles[0], address)]["state"]

    def account(self):
        if not self.known:
            return None
        workers = {
            f"w{n}": Worker(0.0, self.hashes[n], self.last_share[n])
            for n in self.cards
            if self.last_share[n]
        } | self.extra_workers
        return Account(
            self.threshold,
            self.credited,
            self.pending,
            self.accepted,
            self.rejected,
            workers,
            list(self.payments),
        )

    def facts(self):
        answers = dict(self.answers)
        for coin in self.coins:
            answers[f"{coin}/account"] = self.others.get(coin) or self.account()
            # the network and the pool find blocks all the time
            answers[f"{coin}/pool"] = replace(
                answers[f"{coin}/pool"],
                last_block=answers[f"{coin}/pool"].last_block or self.now - 200,
                pool_blocks=[
                    self.now - 60 - n * HOUR for n in range(50) if self.blocks
                ],
            )
        if self.now - self.read.get("rankings", (None, -math.inf))[1] < DAY:
            del answers["rankings"]  # they are asked for once a day
        for source, answer in answers.items():
            if source not in self.down and "*" not in self.down:
                self.read[source] = (answer, self.now)
            elif source.endswith("/record"):  # a file, not a site
                self.read[source] = (answer, self.now)
        local = {
            "profiles": self.profiles,
            "cards": self.cards,
            "rates": self.rates,
            "bench": self.bench,
            "hours": self.hours,
            "uuids": self.uuids or market.present_cards(self.hours, {}),
            "doing": {n: self.doing(n) for n in self.cards},
            "key": self.key,
        }
        asked = {
            name: (value, self.now - at if at <= self.now else math.inf)
            for name, (value, at) in self.read.items()
        }
        return asked | {name: (value, 0) for name, value in local.items()}

    def mines(self, n) -> bool:
        given = self.decision or {"profile": None}
        chosen = given["profile"] and (given["cards"] is None or n in given["cards"])
        return bool(chosen) and n not in self.used

    def doing(self, n) -> str:
        return self.used.get(n) or ("mining" if self.mines(n) else "off")

    def run(self) -> dict:
        self.decision = decide(self.facts(), self.memory, self.now)
        self.memory = json.loads(json.dumps(self.memory))  # as from the files,
        self.memory["samples"] = [  # of which only these are read again
            s for s in self.memory["samples"] if 0 <= self.now - s["time"] <= 8 * DAY
        ]
        self.hours = [h for h in self.hours if 0 <= self.now - h["hour"] <= 8 * DAY]
        for alert in self.decision["alerts"]:
            if self.now - self.sent.get(alert["key"], -math.inf) >= DAY:
                self.sent[alert["key"]] = self.now
                self.alerts.append(alert["text"])
        return self.decision

    def _pass(self, seconds):
        for n in filter(self.mines, self.cards):
            self.hour[n] += seconds
            self.hashes[n] += seconds * HS * self.quality[n]
            self.accepted += round(seconds / 80)
            if self.quality[n]:
                self.last_share[n] = self.now + seconds
            if self.earning:
                earned = getattr(self, self.earning) + seconds * 1e-6
                setattr(self, self.earning, earned)
        self.now += seconds

    def wait(self, seconds, starved=None) -> dict:
        """Lets the time pass and runs once at its end."""
        starved = self.starved if starved is None else starved
        while seconds:
            left = HOUR - self.now % HOUR
            self._pass(min(seconds, left))
            if seconds >= left:
                self.hours += [
                    {
                        "hour": int(self.now - HOUR),
                        "minor": n,
                        "mining_s": round(self.hour[n]),
                        "starved": starved,
                    }
                    for n in self.cards
                ]
                self.hour = dict.fromkeys(self.cards, 0.0)
            seconds -= min(seconds, left)
        return self.run()

    def pass_hours(self, count, **options) -> dict:
        for _ in range(count):
            self.wait(HOUR, **options)
        return self.decision

    def mining(self) -> bool:
        return self.decision["profile"] is not None


# --- the score and the choice


def test_score():
    p = Pool(
        fee=0.01,
        payout_fee=0.0,
        default_threshold=5,
        net_hs=1.0473407780867105e20,
        block_time=189.05172413793105,
        reward=2078.77618959,
        last_block=0,
        pool_blocks=[],
    )
    assert score(125e12, p, 1.0, 0.0) == pytest.approx(1.12253, abs=1e-5)
    assert score(125e12, p, 2.0, 0.1) == pytest.approx(2 * 0.9 * 1.12253, abs=1e-5)


@pytest.mark.parametrize(
    ("other", "hours", "expected"),
    [(1.149, 25, "a"), (1.151, 25, "b"), (1.151, 23, "a"), (1.151, 24, "b")],
)
def test_switch_needs_15_percent_and_24_hours(other, hours, expected):
    since = START - hours * HOUR
    assert pick("a", {"a": 1.0, "b": other}, since, START) == expected


def test_pick_without_a_running_profile():
    assert pick(None, {}, START, START) is None
    assert pick("a", {}, START, START) is None
    assert pick(None, {"a": 1.0, "b": 1.01}, START, START) == "b"
    assert pick("gone", {"a": 1.0, "b": 1.01}, START, START) == "b"


def test_a_better_coin_takes_over_after_a_day():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 1.0
    assert w.run()["profile"] == KRIG["name"]
    w.answers["opal/bid"] = w.answers["opal/second"] = 6.0
    changed = [w.wait(HOUR)["profile"] for _ in range(30)]
    first = changed.index(OPAL["name"])
    assert first + 1 == 24  # its average is ahead earlier
    assert set(changed[first:]) == {OPAL["name"]}
    assert w.alerts == []


def test_one_good_hour_does_not_switch():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 1.0
    w.run()
    w.pass_hours(30)
    w.answers["opal/bid"] = w.answers["opal/second"] = 6.0
    assert w.wait(HOUR)["profile"] == KRIG["name"]
    w.answers["opal/bid"] = w.answers["opal/second"] = 1.0
    assert w.pass_hours(24)["profile"] == KRIG["name"]


def test_only_the_last_24_hours_count():
    w = World(KRIG, OPAL)
    w.answers |= {"opal/bid": 6.0, "opal/second": 6.0, "opal/sells": False}
    w.run()
    w.pass_hours(40)
    w.answers |= {"opal/bid": 1.0, "opal/second": 1.0}
    w.pass_hours(25)
    w.answers["opal/sells"] = True
    assert w.pass_hours(2)["profile"] == KRIG["name"]


def test_many_samples_in_one_hour_count_once():
    w = World(KRIG, OPAL)
    w.first("pearl", "mining")  # so there is a sample every 5 minutes
    w.run()
    w.pass_hours(23)
    w.answers |= {"opal/bid": 3.0, "opal/second": 3.0}
    for _ in range(11):
        w.wait(300)
    assert len(w.memory["samples"]) == 24 + 11
    w.first("pearl", "normal")
    assert w.wait(300)["profile"] == KRIG["name"]  # 1.06 or so, not 1.3


def test_the_selling_fee_and_the_rate_count():
    dear = OPAL | {"exchange": OPAL["exchange"] | {"sell_fee": 0.5}}
    w = World(dear, KRIG)
    assert w.run()["profile"] == KRIG["name"]
    w = World(KRIG, ONE)
    w.rates[ONE["name"]]["hs"] = 1.2 * HS
    assert w.run()["profile"] == ONE["name"]


# --- who may mine


def facts(**changes) -> dict:
    """Everything `eligible` looks at, good and new; "price" stands for "pearl/price"."""
    w = World()
    found = w.facts()
    found |= {
        "pearl/price": (1.5, 0),
        "pearl/first": (First("normal"), 0),
    }
    for source, fact in changes.items():
        name = source if source in found else f"pearl/{source}"
        found[name] = fact
    return found


def test_the_good_profile_is_eligible():
    assert eligible(KRIG, facts(), START, False) == []
    assert eligible(KRIG, facts(), START, True) == []


POOL = replace(World().answers["pearl/pool"], last_block=START)
A_WEEK = 7 * 4 * score(HS, POOL, 1.5, 0)
LISTED = Account(5.0, 1.0, 0.0, 0, 0, {}, [])


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize(
    ("source", "good", "bad", "word"),
    [
        ("first", First("mining"), First("waiting"), "first payout"),
        ("first", First("mining"), First("confirming"), "first payout"),
        ("first", First("mining"), First("mining", blind=True), "first payout"),
        ("unconfirmed", [], [Payment("x", 0, 5)], "arrived"),
        ("record", RECORD, None, "record"),
        (
            "record",
            RECORD,
            RECORD | {"accepts_mining_payouts": False},
            "accepts_mining_payouts",
        ),
        ("key", True, False, "key"),
        ("address", True, False, "address"),
        ("minimum", 3.3, 3.4, "threshold"),
        ("account", LISTED, replace(LISTED, threshold=4.9), "threshold"),
        ("account", LISTED, replace(LISTED, payouts_on=False), "payouts"),
        ("pool", POOL, replace(POOL, payout_fee=None), "payout"),
        ("normal", 5.0, 5.1, "back to 5.1"),
        ("sells", True, False, "sale"),
        ("depth", 1.001 * A_WEEK, 0.999 * A_WEEK, "week"),
        ("rates", {KRIG["name"]: {"hs": HS}}, {}, "benchmark"),
        (
            "pool",
            replace(POOL, last_block=START - 7200),
            replace(POOL, last_block=START - 7201),
            "2 hours",
        ),
        (
            "fork",
            160_001,
            160_000,
            "fork",
        ),
    ],
)
def test_a_clear_no_stops_at_once(source, good, bad, word, running):
    assert eligible(KRIG, facts(**{source: (good, 0)}), START, running) == []
    reasons = eligible(KRIG, facts(**{source: (bad, 0)}), START, running)
    assert len(reasons) == 1
    assert word in reasons[0]
    assert ADDRESS not in reasons[0]


def test_a_no_stays_a_no_until_there_is_a_new_answer():
    for running in (False, True):
        assert eligible(KRIG, facts(sells=(False, 20 * HOUR)), START, running)


@pytest.mark.parametrize(
    ("source", "value", "fresh"),
    [
        ("price", 1.5, 600),
        ("sells", True, 3 * HOUR),
        ("deposits", True, 3 * HOUR),
        ("depth", 1e6, 3 * HOUR),
        ("pool", POOL, HOUR),
    ],
)
def test_old_answers_keep_only_a_running_profile(source, value, fresh):
    def reasons(age, running):
        # An old answer about the chain names an old block.
        given = replace(value, last_block=START - age) if source == "pool" else value
        return eligible(KRIG, facts(**{source: (given, age)}), START, running)

    assert reasons(fresh, False) == []
    assert len(reasons(fresh + 1, False)) == 1
    assert reasons(DAY - 1, True) == []
    assert reasons(DAY + 1, True) != []
    assert eligible(KRIG, facts(**{source: (None, math.inf)}), START, True) != []


def test_an_address_answer_may_be_a_day_old():
    assert eligible(KRIG, facts(address=(True, DAY - 1)), START, False) == []
    assert len(eligible(KRIG, facts(address=(True, DAY)), START, True)) == 1
    assert len(eligible(KRIG, facts(address=(None, math.inf)), START, True)) == 1


@pytest.mark.parametrize(("block_time", "reasons"), [(200.0, 0), (200.1, 1)])
def test_slow_blocks(block_time, reasons):
    given = facts(pool=(replace(POOL, block_time=block_time), 0), block_time=(100.0, 0))
    assert len(eligible(KRIG, given, START, True)) == reasons


def test_the_usual_block_time_is_the_median_of_a_week():
    w = World()
    w.run()
    w.pass_hours(100)
    pool = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(pool, block_time=379.0)
    assert w.wait(HOUR)["profile"]
    w.answers["pearl/pool"] = replace(pool, block_time=381.0)
    assert w.wait(HOUR)["profile"] is None
    assert "blocks" in w.decision["why"]
    assert w.pass_hours(24 * 7)["profile"]  # by then it is the usual time


def test_a_new_address_has_the_default_threshold():
    new = facts(account=(None, 0), first=(First(), 0))
    assert eligible(KRIG, new, START, True) == []
    new["pearl/pool"] = (replace(POOL, default_threshold=4.9), 0)
    assert len(eligible(KRIG, new, START, True)) == 1


def test_an_address_the_pool_knew_has_no_default_threshold():
    known = facts(account=(None, 0), first=(First("normal", seen=True), 0))
    assert len(eligible(KRIG, known, START, True)) == 1


def test_an_unknown_threshold_is_not_compared_with_the_usual_one():
    first = (First("normal", seen=True), 0)
    known = facts(account=(None, 0), first=first, normal=(5.0, 0))
    assert len(eligible(KRIG, known, START, True)) == 1


def test_a_first_failed_account_answer_is_not_a_new_address():
    never = facts(account=(None, math.inf), first=(First(), 0))
    assert len(eligible(KRIG, never, START, True)) == 1


def test_fork_height_passed():
    ready = make("pearl-new", after_fork=True)
    passed = facts(fork=(160_000, 0), rates=({ready["name"]: {"hs": HS}}, 0))
    assert eligible(ready, passed, START, True) == []


def test_the_fork_height_alerts_once_and_stops_only_the_old_profile():
    ready = make("pearl-new", after_fork=True)
    w = World(KRIG, ready)
    w.rates[ready["name"]]["hs"] = 0.8 * HS
    w.run()
    w.answers["pearl/fork"] = 160_005
    assert w.wait(HOUR)["profile"] == KRIG["name"]
    assert len(w.alerts) == 1
    assert "160005" in w.alerts[0]
    pool = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(pool, height=160_005)
    assert w.wait(HOUR)["profile"] == ready["name"]
    w.pass_hours(30)
    assert len(w.alerts) == 1


def test_an_unread_minimum_warns_after_3_days_and_stops_after_7():
    w = World()
    w.run()
    w.down = {"pearl/minimum"}
    w.pass_hours(71)
    assert w.alerts == []
    w.pass_hours(1)
    assert len(w.alerts) == 1
    assert w.pass_hours(95)["profile"]
    assert len(w.alerts) == 1
    assert w.wait(HOUR)["profile"] is None
    assert len(w.alerts) == 2


@pytest.mark.parametrize("read_once", [True, False])
def test_the_minimum_of_another_coin_warns_too(read_once):
    w = World(KRIG, OPAL)
    if read_once:
        w.run()
    w.down = {"opal/minimum"}
    w.run()
    w.pass_hours(71)
    assert w.alerts == []
    w.wait(HOUR)
    assert w.decision["profile"] == KRIG["name"]
    assert len(w.alerts) == 1


def test_a_fork_height_never_read_warns_after_3_days():
    w = World(KRIG, OPAL)  # and nobody is asked about opal
    w.down = {"pearl/fork", "opal/fork"}
    w.run()
    w.pass_hours(71)
    assert w.alerts == []
    w.wait(HOUR)
    assert w.mining()
    assert len(w.alerts) == 1
    assert "pearl" in w.alerts[0]


def test_an_unread_fork_height_warns_and_stops_nothing():
    w = World()
    w.run()
    w.down = {"pearl/fork"}
    w.pass_hours(71)
    assert w.alerts == []
    w.pass_hours(2)
    assert w.mining()
    assert len(w.alerts) == 1


def test_hours_without_any_answer_of_the_pool():
    w = World()
    w.run()
    w.down = {"pearl/pool", "pearl/second"}
    assert w.pass_hours(23)["profile"]
    assert w.pass_hours(2)["profile"] is None


def test_the_price_needs_a_second_source_within_ten_percent():
    w = World()
    w.answers["pearl/second"] = 1.5 / 1.1
    assert w.run()["profile"]
    w = World()
    w.answers["pearl/second"] = 1.5 / 1.101
    assert w.run()["profile"] is None
    assert "price" in w.decision["why"]


def test_a_running_profile_keeps_the_last_price_both_agreed_on():
    w = World()
    w.run()
    w.answers["pearl/bid"] = 9.9
    assert w.pass_hours(23)["profile"]
    assert w.pass_hours(2)["profile"] is None
    w.answers["pearl/bid"] = 1.5
    assert w.wait(300)["profile"]


def test_deposits_may_be_closed_for_six_hours():
    w = World()
    w.run()
    w.answers["pearl/deposits"] = False
    w.wait(HOUR)
    assert w.pass_hours(6)["profile"]  # exactly 6 hours after the first no
    assert w.wait(300)["profile"] is None
    w.answers["pearl/deposits"] = True
    assert w.wait(300)["profile"]
    w.answers["pearl/deposits"] = False
    assert w.pass_hours(6)["profile"]  # it counts from the start again


def test_no_eligible_profile():
    w = World(KRIG, OPAL)
    w.answers |= {"pearl/sells": False, "opal/sells": False}
    assert w.run()["profile"] is None
    assert w.decision["cards"] is None
    w.pass_hours(24)
    assert len(w.alerts) == 1
    assert w.wait(HOUR)["profile"] is None
    assert "opal: the exchange" in w.decision["why"]  # whose reason it is
    w.answers["opal/sells"] = True
    assert w.wait(HOUR)["profile"] == OPAL["name"]


def test_another_reason_alerts_again():
    w = World()
    w.answers["pearl/sells"] = False
    w.run()
    w.answers["pearl/address"] = False
    w.wait(300)
    assert len(w.alerts) == 2
    assert "address" in w.alerts[1]


def test_a_short_silence_while_paused_is_no_alert():
    w = World(normal=False)
    w.first("pearl", "waiting")
    w.credited, w.pending = 4.0, 3.0
    w.run()
    w.down = {"pearl/bid"}
    w.pass_hours(5)
    assert not w.mining()
    assert w.alerts == []


def test_an_alert_stays_in_the_decision_for_half_a_day():
    w = World()
    w.answers["pearl/sells"] = False
    w.run()
    assert len(w.pass_hours(11)["alerts"]) == 1
    assert w.wait(HOUR)["alerts"] == []


@pytest.mark.parametrize("fee", ["0", None, math.nan, math.inf])
def test_a_damaged_fee_in_the_record(fee):
    w = World()
    w.payments = [Payment("aa11", w.now - 25 * HOUR, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (1.0, "settled")}
    w.answers["pearl/record"] = RECORD | {"deposit_page_fee": fee}
    assert w.run()["profile"] is None
    assert "deposit_page_fee" in w.decision["why"]
    assert w.memory["payouts"] == []


def test_no_payout_record():
    w = World(KRIG, OPAL)
    w.answers["opal/record"] = None
    assert w.run()["profile"] == KRIG["name"]
    w.answers["pearl/record"] = None
    assert w.wait(300)["profile"] is None
    assert "no payout record for pearl" in w.decision["why"]


def test_no_profile_installed():
    w = World()
    w.profiles = []
    assert w.run()["profile"] is None
    assert len(w.alerts) == 1


def test_the_decision_is_what_the_controller_reads(tmp_path):
    w = World()
    file = tmp_path / "decision.json"
    file.write_text(json.dumps(w.run()))
    read = read_decision(file, w.now, False)
    assert (read.valid, read.profile, read.cards) == (True, KRIG["name"], None)
    assert read_decision(file, w.now + 3 * HOUR - 1, False).valid
    assert not read_decision(file, w.now + 3 * HOUR, False).valid


# --- the exchange key and the payouts


def test_no_key_no_mining():
    w = World()
    w.key = False
    w.down = {f"pearl/{name}" for name in ("minimum", "address", "arrived")}
    assert w.run()["profile"] is None
    assert "key" in w.decision["why"]
    w.pass_hours(100)
    assert not w.mining()
    assert {"key" in text for text in w.alerts} == {True}
    assert len(w.alerts) == 1


def test_a_key_that_is_lost_gives_one_alert():
    w = World()
    w.run()
    w.key = False
    w.down = {f"pearl/{name}" for name in ("minimum", "address", "arrived")}
    w.pass_hours(100)
    assert len(w.alerts) == 1


def test_a_minimum_never_read_alerts_now_and_after_3_days():
    w = World()
    w.down = {"pearl/minimum"}
    w.run()
    assert not w.mining()
    w.pass_hours(71)
    assert len(w.alerts) == 1
    w.pass_hours(100)
    assert len(w.alerts) == 2


def test_all_cards_mine_for_the_first_payout():
    """The pause before it limits what can be lost, however many cards there are."""
    w = World(normal=False)
    assert w.run()["profile"] and w.decision["cards"] is None


def test_paused_first_payout_stops_mining():
    w = World(normal=False)
    w.credited, w.pending = 3.0, 2.9
    assert w.run()["profile"]
    w.pending = 3.0
    assert w.wait(300)["profile"] is None
    assert w.state() == "waiting"
    w.credited, w.pending = 0.1, 0.0
    w.payments = [Payment("aa11", w.now, 6.0)]
    assert w.wait(300)["profile"] is None
    assert w.state() == "confirming"
    assert w.alerts == []
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    assert w.wait(300)["profile"]
    assert w.state() == "normal"
    assert w.decision["cards"] is None
    assert w.alerts == []


def test_alerts_of_the_first_payout_all_go_out():
    w = World(normal=False)
    w.payments = [Payment(name, w.now, 6.0) for name in ("aa", "bb", "cc")]
    w.run()
    assert len(w.alerts) == 2  # two of the same amount
    w.pass_hours(25)
    assert len(w.alerts) == 3


def test_a_silent_pool_pauses_the_first_payout_phase_without_an_alert():
    w = World(normal=False)
    w.run()
    w.down = {"pearl/account"}
    assert w.wait(1800)["profile"]
    assert w.wait(300)["profile"] is None
    assert w.alerts == []
    w.down = set()
    assert w.wait(300)["profile"]


def test_a_new_address_mines_until_the_pool_should_know_it():
    w = World(normal=False)
    w.known = False
    assert w.run()["profile"]
    assert w.pass_hours(5)["profile"]
    assert w.wait(HOUR)["profile"] is None  # six hours of work, nothing credited


def test_an_address_the_pool_forgets_is_a_missing_answer():
    w = World()
    w.run()
    w.known = False
    assert w.wait(HOUR)["profile"] is None
    assert "threshold" in w.decision["why"]
    assert "credited" not in w.memory["samples"][-1]["coins"]["pearl"]


def test_unconfirmed_later_payout_pauses():
    w = World()
    w.payments = [Payment("aa11", w.now - 23 * HOUR, 6.0)]
    assert w.run()["profile"]
    assert w.wait(2 * HOUR)["profile"] is None
    assert len(w.alerts) == 1
    assert "6 " in w.alerts[0]
    w.answers["pearl/arrived"] = {"aa11": (4.0, "settled")}  # not all of it
    assert w.wait(300)["profile"] is None


def test_an_underpaid_first_payout_is_no_confirmation():
    w = World(normal=False)
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (1.0, "settled")}
    w.run()
    w.pass_hours(25)
    assert w.state() == "confirming"
    assert w.memory["payouts"] == []
    assert len(w.alerts) == 1
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}  # corrected
    assert w.wait(300)["profile"]
    assert len(w.memory["payouts"]) == 1


@pytest.mark.parametrize("state", ["normal", "mining"])
def test_a_payout_the_pool_no_longer_lists_must_still_arrive(state):
    w = World(normal=False)
    w.first("pearl", state)
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    w.payments = []
    assert w.pass_hours(25)["profile"] is None
    assert len(w.alerts) == 1
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    assert w.wait(300)["profile"]
    assert w.pass_hours(30)["profile"]
    assert len(w.memory["payouts"]) == 1


def test_a_first_payout_is_found_again_in_the_list_of_open_ones():
    w = World(normal=False)
    before = json.dumps(w.memory["first"])
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    w.memory["first"] = json.loads(before)  # killed before first.json was written
    w.payments = []
    assert w.wait(300)["profile"] is None
    assert w.state() == "confirming"


def test_a_payout_listed_twice_is_booked_once():
    w = World()
    w.payments = [Payment("aa11", w.now, 6.0)] * 2
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.run()
    assert len(w.memory["payouts"]) == 1


def test_an_unconfirmed_payout_alerts_while_another_coin_runs():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 6.0
    w.payments = [Payment("aa11", w.now - 25 * HOUR, 6.0)]
    w.answers["opal/arrived"] = {"aa11": (6.0, "settled")}
    assert w.run()["profile"] == OPAL["name"]
    assert len(w.alerts) == 1


def test_the_fee_at_the_time_of_a_payout_counts():
    w = World()
    pool = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(pool, payout_fee=0.3)
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    w.answers["pearl/pool"] = pool
    w.answers["pearl/arrived"] = {"aa11": (5.7, "settled")}
    w.wait(300)
    assert [row["amount"] for row in w.memory["payouts"]] == ["5.7"]


@pytest.mark.parametrize("known", ["later", "after the pool has dropped it", "never"])
def test_a_fee_that_is_not_known_yet(known):
    w = World()
    pool = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(pool, payout_fee=None)
    w.payments = [Payment("aa11", w.now, 6.0)]
    if known == "never":
        w.down = {"pearl/pool"}
    w.run()
    if known.startswith("after"):
        w.payments = []
    w.answers["pearl/pool"] = replace(pool, payout_fee=0.3)
    w.wait(300)
    w.answers["pearl/pool"] = pool
    paid = 6.0 if known == "never" else 5.7
    w.answers["pearl/arrived"] = {"aa11": (paid, "settled")}
    w.wait(300)
    assert [row["amount"] for row in w.memory["payouts"]] == [str(paid)]


@pytest.mark.parametrize("pool", ["luckypool", "kryptex"])
def test_a_fee_that_is_not_known_is_not_taken_from_another_pool(pool):
    """Kryptex sends all of a payout: that says nothing of one that LuckyPool sent."""
    w = World()
    known = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(known, payout_fee=None)
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    assert w.memory["sent"]["pearl"]["aa11"][3] is None
    w.profiles = [KRIG | {"pool": pool}]  # the same address, perhaps at Kryptex
    w.payments = []
    w.answers["pearl/pool"] = replace(known, payout_fee=0.0)
    w.wait(300)
    fee = 0.0 if pool == "luckypool" else None
    assert w.memory["sent"]["pearl"]["aa11"][3] == fee


def test_a_coin_that_is_uninstalled_before_its_payout_arrives():
    w = World(OPAL, KRIG)
    w.credited, w.earning = 0.0, None
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.answers["opal/arrived"] = {"aa11": (6.0, "settled")}
    w.run()
    w.profiles, w.coins = [OPAL], {"opal"}
    w.pass_hours(3)
    assert len(w.alerts) == 1
    assert "pearl" in w.alerts[0]
    assert "payout" in w.alerts[0]
    w.memory["payouts"].append({"coin": "pearl", "txid": "aa11"})  # by hand
    w.wait(300)
    assert not any("pearl" in topic for topic in w.memory["told"])


def test_a_payout_is_followed_although_its_record_is_gone():
    w = World()
    w.payments = [Payment("aa11", w.now, 6.0), Payment("bb22", w.now, 5.5)]
    w.run()
    w.answers["pearl/record"] = None
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.pass_hours(25)
    assert not w.mining()
    assert [row["txid"] for row in w.memory["payouts"]] == ["aa11"]
    assert any("5.5" in text for text in w.alerts)


def test_payout_fees_are_no_missing_money():
    w = World()
    w.answers["pearl/pool"] = replace(w.answers["pearl/pool"], payout_fee=0.3)
    w.answers["pearl/record"] = RECORD | {"deposit_page_fee": 0.2}
    w.payments = [Payment("aa11", w.now - 25 * HOUR, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (5.5, "settled")}
    assert w.run()["profile"]
    # What has once arrived stays so, whatever the fees are later.
    w.answers["pearl/record"] = RECORD
    assert w.wait(300)["profile"]
    w.payments = [Payment("bb22", w.now - 25 * HOUR, 6.0)]
    w.answers["pearl/arrived"] = {"bb22": (5.5, "settled")}
    assert w.wait(300)["profile"] is None


# --- the benchmark


def test_bench_schedule_overrides_ranking_but_not_payout_checks():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 0.1
    block = {"profile": OPAL["name"], "cards": [2], "from": w.now, "to": w.now + 7200}
    w.bench = [block]
    given = w.run()
    assert (given["profile"], given["cards"]) == (OPAL["name"], [2])
    w.answers["opal/address"] = False
    assert w.wait(300)["profile"] is None
    assert "address" in w.decision["why"]
    w.answers["opal/address"] = True
    assert w.wait(300)["profile"] == OPAL["name"]
    w.now = block["to"]
    assert w.run()["profile"] == KRIG["name"]
    assert w.decision["cards"] is None


@pytest.mark.parametrize(
    ("source", "value"),
    [("sells", False), ("fork", 160_000), ("depth", None), ("depth", 0.0)],
)
def test_the_benchmark_too_needs_a_coin_that_can_be_mined_and_sold(source, value):
    w = World()
    w.rates = {}
    w.bench = [{"profile": KRIG["name"], "cards": [2], "from": 0, "to": w.now + DAY}]
    assert w.run()["profile"] == KRIG["name"]
    w.answers[f"pearl/{source}"] = value
    if value is None:
        w.down = {f"pearl/{source}"}
        w.read.pop(f"pearl/{source}")
    assert w.wait(300)["profile"] is None


def test_the_benchmark_too_may_live_on_old_answers():
    w = World()
    w.bench = [{"profile": KRIG["name"], "cards": [2], "from": 0, "to": w.now + DAY}]
    w.run()
    w.down = {"pearl/second", "pearl/sells"}
    assert w.pass_hours(20)["profile"]


def test_a_pool_this_job_cannot_read():
    other = KRIG | {"pool": "another"}
    w = World(other)
    assert w.run()["profile"] is None
    assert "pool" in w.decision["why"]


def test_the_benchmark_keeps_its_cards_before_the_first_payout():
    w = World(normal=False)
    w.bench = [
        {"profile": KRIG["name"], "cards": [2, 3], "from": w.now, "to": w.now + 7200}
    ]
    assert w.run()["cards"] == [2, 3]


def test_a_sample_says_how_old_the_pool_s_figures_are():
    w = World()
    w.pass_hours(2)
    w.down = {"pearl/account"}
    w.pass_hours(1)
    ages = [
        sample["coins"]["pearl"].get("account_age") for sample in w.memory["samples"]
    ]
    assert ages[0] == 0 and ages[-1] in (None, 300)


def test_profile_without_rate_only_in_bench():
    w = World(KRIG, ONE)
    del w.rates[ONE["name"]]
    del w.rates[KRIG["name"]]
    assert w.run()["profile"] is None
    w.bench = [{"profile": ONE["name"], "cards": [1], "from": w.now, "to": w.now + 900}]
    assert w.wait(300)["profile"] == ONE["name"]
    w.bench = [{"profile": "nobody", "cards": [1], "from": 0, "to": w.now + 9000}]
    assert w.wait(300)["profile"] is None
    w.bench = []
    assert w.wait(300)["profile"] is None


def test_the_benchmark_is_not_judged():
    w = World()
    w.quality = dict.fromkeys(w.cards, 0.1)
    end = w.now + 20 * HOUR
    w.bench = [{"profile": KRIG["name"], "cards": [0], "from": 0, "to": end}]
    w.run()
    w.pass_hours(20)
    assert w.decision["cards"] is None  # and not afterwards either
    w.quality = dict.fromkeys(w.cards, 1.0)
    w.pass_hours(20)
    assert w.decision["cards"] is None
    assert w.alerts == []


# --- credited work


def slow(factor, hours, **options) -> World:
    w = World()
    w.quality = dict.fromkeys(w.cards, factor)
    w.run()
    w.pass_hours(hours, **options)
    return w


@pytest.mark.parametrize("factor, alerts", [(0.8, 1), (0.9, 0)])
def test_a_little_less_than_the_benchmark_says_so_and_goes_on(factor, alerts):
    w = slow(factor, 5)
    assert not w.alerts  # 20 hours of the four cards
    w.pass_hours(20)
    assert w.mining() and len(w.alerts) == alerts
    assert all("85%" in text for text in w.alerts)


def test_half_of_the_benchmarked_work_over_six_mining_hours():
    assert slow(0.51, 12).mining()
    assert slow(0.49, 5).mining()
    w = slow(0.49, 6)
    assert not w.mining()
    assert "credited" in w.decision["why"]
    assert len(w.alerts) == 1
    assert "card" not in w.alerts[0]


def test_a_number_that_was_another_card():
    hours = [
        {"hour": hour, "minor": minor, "uuid": uuid}
        for hour, uuids in enumerate(("AB", "AB", "BA", "BA"))
        for minor, uuid in enumerate(uuids)
    ]

    def left(hours, status=None):
        uuids = market.present_cards(hours, status or {})
        return market.of_present_cards(hours, uuids)

    assert left(hours) == hours[4:]
    assert left(hours[:4]) == hours[:4]
    # before the first hour after a restart is over, the controller knows it already
    cards = {"0": {"uuid": "B"}, "1": {"uuid": "A"}, "2": {"doing": "off"}}
    assert left(hours[:4], {"cards": cards}) == []
    twice = [hours[4], hours[4] | {"uuid": "A"}, hours[5]]  # the clock was set back
    assert left(twice) == [hours[5]]
    old = [{"hour": -1, "minor": 0}]  # by an earlier version
    assert left(old) == old
    assert left(old + hours[:4]) == hours[:4]


def test_an_hour_of_two_cards_does_not_count():
    hour = START // HOUR * HOUR
    ran = {"profile": KRIG["name"], "since": 0.0, "bench": False}
    samples = [
        {
            "time": hour + n * HOUR,
            "ran": ran,
            "coins": {"pearl": {"hashes": {"w0": n * 9e15}}},
        }
        for n in range(2)
    ]
    line = {"hour": hour, "minor": 0, "mining_s": 1200, "starved": False}
    assert len(market.work(KRIG, [line], samples)) == 1
    assert market.work(KRIG, [line | {"mixed": True}], samples) == []


def test_the_trial_of_another_card_is_forgotten():
    w = World()
    w.run()
    w.pass_hours(1)
    w.uuids = {n: f"GPU-{n}" for n in w.cards}
    w.wait(300)
    trials = {
        f"{KRIG['name']} {n}": {"state": "good", "at": w.now, "tries": 0}
        for n in (1, 2)
    }
    w.memory["trials"] |= trials | {KRIG["name"]: trials[f"{KRIG['name']} 1"]}
    w.uuids[1] = "GPU-new"
    w.memory["mining"] = dict.fromkeys("0123", 1.0)
    w.wait(300)
    assert w.memory["mining"]["1"] != 1.0 == w.memory["mining"]["2"]
    assert set(w.memory["trials"]) == {KRIG["name"], f"{KRIG['name']} 2"}
    assert w.memory["uuids"]["1"] == "GPU-new"


def test_which_hours_of_a_card_count():
    hour = START // HOUR * HOUR
    line = {"hour": hour, "minor": 0, "mining_s": 1200, "starved": False}
    ran = {"profile": KRIG["name"], "since": 0.0, "bench": False}
    made = {"w0": 7e15, "w1": 5e15}
    samples = [
        {"time": at, "ran": ran, "coins": {"pearl": {"hashes": hashes}}}
        for at, hashes in ((hour, {"w0": 0, "w1": 0}), (hour + HOUR, made))
    ]
    idle = line | {"minor": 1, "mining_s": 0}  # work of the hour before, booked late
    (one,) = market.work(KRIG, [line, idle], samples)
    assert (one.card, one.mined, one.hashes) == (0, 1200, 7e15)
    # After the clock was set back the controller writes the hour once more.
    assert market.work(KRIG, [line, line | {"mining_s": 600}], samples) == []


@pytest.mark.parametrize("minutes", [1, 5])
def test_runs_some_minutes_past_the_hour(minutes):
    w = World()
    w.now += minutes * 60
    w.quality = dict.fromkeys(w.cards, 0.45)
    w.run()
    assert w.pass_hours(6)["profile"]  # the first hour was not a whole one
    assert w.wait(HOUR)["profile"] is None
    trials = [bool(w.wait(HOUR)["profile"]) for _ in range(5)]
    assert trials == [True, False, False, True, False]


def test_a_short_trial_goes_on():
    w = slow(0.1, 6)
    w.wait(HOUR)
    assert w.mining()
    w.wait(2700)
    w.used = dict.fromkeys(w.cards, "used")
    w.wait(900)
    assert w.mining()  # 45 minutes are too few to judge by
    w.used = {}
    assert w.wait(HOUR)["profile"] is None


def test_the_pause_before_a_trial_is_a_whole_hour():
    w = slow(0.1, 6)
    w.memory["trials"][KRIG["name"]]["at"] += 1200
    assert w.wait(HOUR)["profile"] is None
    assert w.wait(900)["profile"]


def test_only_the_last_six_hours_count():
    w = slow(1.0, 24)
    w.quality = dict.fromkeys(w.cards, 0.0)
    assert w.pass_hours(3)["profile"]  # exactly half is enough
    assert w.wait(HOUR)["profile"] is None


def sample(after_the_hour, hashes, profile=KRIG["name"], since=0, bench=False):
    ran = {"profile": profile, "since": since, "bench": bench}
    coins = {"pearl": {"hashes": {"w0": hashes}}}
    return {"time": NOON + after_the_hour, "ran": ran, "coins": coins}


@pytest.mark.parametrize(
    ("before", "after", "rows"),
    [
        (sample(0, 1.0), sample(HOUR, 3.0), 1),
        (sample(420, 1.0), sample(HOUR + 420, 3.0), 1),
        (sample(421, 1.0), sample(HOUR, 3.0), 0),
        (sample(0, 1.0), sample(HOUR + 421, 3.0), 0),
        (sample(9, 1.0), sample(HOUR, 3.0, since=NOON + 9), 1),
        (sample(9, 1.0), sample(HOUR, 3.0, since=NOON + 10), 0),
        (sample(9, 1.0), sample(HOUR, 3.0, profile="another"), 0),
        (sample(9, 1.0), sample(HOUR, 3.0, bench=True), 0),
        (sample(9, 1.0), sample(HOUR, 0.9), 0),
        (sample(9, 1.0), sample(2 * HOUR, 3.0), 0),
    ],
)
def test_which_hours_count(before, after, rows):
    hour = {"hour": NOON, "minor": 0, "mining_s": 3000, "starved": False}
    found = work(KRIG, [hour], [before, after])
    assert found == [Work(before["time"], 0, 3000, 2.0)] * rows


def test_hours_that_nobody_can_attribute_do_not_count():
    w = slow(0.49, 3)
    w.down = {"pearl/account"}  # no counters for four hours
    w.pass_hours(4)
    w.down = set()
    assert w.pass_hours(2)["profile"]
    assert w.pass_hours(2)["profile"] is None


def test_a_removed_profile_leaves_no_alert_behind():
    w = slow(0.1, 6)
    w.profiles = [ONE]
    w.rates[ONE["name"]] = {"hs": HS}
    w.wait(300)
    assert w.memory["trials"] == {}
    assert w.memory["told"] == []


def test_a_counter_that_starts_again_at_zero_does_not_count():
    w = slow(0.8, 7)
    w.hashes = dict.fromkeys(w.cards, 0.0)
    assert w.pass_hours(7)["profile"]


@pytest.mark.parametrize(
    ("state", "samples"),
    [("normal", 2), ("mining", 13), ("waiting", 13), ("confirming", 13)],
)
def test_how_often_samples_are_taken(state, samples):
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 1.0
    w.first("pearl", state, txid="aa11")
    w.first("opal", "mining")  # but it never runs
    w.answers["opal/sells"] = False
    w.credited = 5.0
    w.run()
    for _ in range(12):
        w.wait(300)
    assert w.state() == state
    assert len(w.memory["samples"]) == samples


def test_samples_go_on_through_a_silence_and_show_the_balance_after_the_payout():
    w = World(normal=False)
    w.run()
    w.down = {"pearl/account"}
    for _ in range(11):
        w.wait(300)
    assert not w.mining()
    assert len(w.memory["samples"]) == 12
    w.down = set()
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.wait(300)
    w.credited = 0.25
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.wait(300)
    assert w.state() == "normal"
    assert len(w.memory["samples"]) == 14
    assert w.memory["samples"][-1]["coins"]["pearl"]["credited"] == 0.25
    w.wait(300)
    assert len(w.memory["samples"]) == 14


def test_the_counter_of_a_worker_that_is_away_is_kept():
    w = slow(1.0, 2)
    w.last_share[1] = 0.0  # the pool leaves it out
    w.used = {1: "used"}
    before = w.hashes[1]
    w.pass_hours(3)
    assert w.memory["samples"][-1]["coins"]["pearl"]["hashes"]["w1"] == before


def test_good_trial_restores_the_profile():
    w = slow(0.3, 5)
    assert w.wait(HOUR)["profile"] is None
    seen = []
    for hour in range(1, 9):
        if hour == 8:
            w.quality = dict.fromkeys(w.cards, 1.0)
        cards = w.wait(HOUR)["cards"]
        seen.append(len(cards) if cards else 0)
    # one hour of pause, a trial, two hours, a trial, four hours, a trial
    assert seen == [1, 0, 0, 1, 0, 0, 0, 0]
    assert w.wait(HOUR)["cards"] is not None
    assert w.wait(HOUR)["profile"]
    assert w.decision["cards"] is None
    assert len(w.alerts) == 1
    w.pass_hours(12)
    assert w.decision["cards"] is None  # its bad hours are forgotten
    w.quality = dict.fromkeys(w.cards, 0.0)
    while w.wait(HOUR)["profile"]:
        pass
    assert w.wait(HOUR)["profile"]  # the next trial is after an hour again
    assert len(w.decision["cards"]) == 1


def test_a_trial_for_work_does_not_wait_for_income():
    w = slow(0.1, 6)
    w.earning, w.blocks = None, False
    w.quality = dict.fromkeys(w.cards, 1.0)
    w.pass_hours(2)
    assert w.mining()
    assert w.decision["cards"] is None


def test_trials_are_never_more_than_twelve_hours_apart():
    w = slow(0.1, 6)
    trials = [len(w.wait(HOUR)["cards"] or []) for _ in range(80)]
    starts = [hour for hour, cards in enumerate(trials, 1) if cards]
    assert starts == [1, 4, 9, 18, 31, 44, 57, 70]
    assert set(trials) == {0, 1}


def test_a_trial_waits_for_a_card_to_mine_on():
    w = slow(0.1, 6)
    w.quality = dict.fromkeys(w.cards, 1.0)
    w.used = dict.fromkeys(w.cards, "used")
    w.pass_hours(5)
    assert w.mining()
    assert len(w.decision["cards"]) == 1
    w.used = {0: "used", 1: "used", 2: "out"}
    assert w.wait(300)["cards"] == [3]
    w.pass_hours(2)
    assert w.decision["cards"] is None


def test_each_trial_takes_another_card():
    w = slow(0.1, 6)
    cards = [w.wait(HOUR)["cards"] for _ in range(20)]
    used = [given[0] for given in cards if given]
    assert len(set(used)) == len(used) == 4


def test_a_trial_does_not_stop_a_better_profile():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 1.4
    w.quality = dict.fromkeys(w.cards, 0.1)
    w.run()
    w.pass_hours(6)
    assert w.decision["profile"] == OPAL["name"]
    w.quality = dict.fromkeys(w.cards, 1.0)
    # pearl pays 7% more, not 15: no reason to stop three cards for an hour
    assert {w.wait(HOUR)["profile"] for _ in range(14)} == {OPAL["name"]}


def test_a_trial_may_stop_a_much_worse_profile():
    w = World(KRIG, OPAL)
    w.answers["opal/bid"] = w.answers["opal/second"] = 0.5
    w.quality = dict.fromkeys(w.cards, 0.1)
    w.run()
    w.pass_hours(6)
    assert w.decision["profile"] == OPAL["name"]
    w.quality = dict.fromkeys(w.cards, 1.0)
    assert w.wait(HOUR)["profile"] == KRIG["name"]
    assert len(w.decision["cards"]) == 1
    assert w.wait(HOUR)["cards"] is None
    assert w.decision["profile"] == KRIG["name"]


def test_one_weak_card():
    w = World()
    w.quality[2] = 0.4
    w.run()
    w.pass_hours(5)
    assert w.alerts == []
    w.wait(HOUR)
    assert list(w.decision["restart"]) == ["2"]
    assert len(w.alerts) == 1
    assert "card 2" in w.alerts[0]
    cards = [w.wait(HOUR)["cards"] for _ in range(12)]
    rest = [0, 1, 3]
    # the hour after the restart, then trials after 1, 2 and 4 hours
    expected = [rest, None, rest, rest, None, rest, rest, rest, rest, None, rest, rest]
    assert cards == expected
    w.quality[2] = 1.0
    for _ in range(12):
        w.wait(HOUR)
    assert w.decision["cards"] is None
    assert list(w.decision["restart"]) == ["2"]
    assert len(w.alerts) == 1


def test_a_paused_card_is_no_evidence_against_its_profile():
    w = World(KRIG, OPAL)
    w.quality[2] = 0.4
    w.run()
    w.pass_hours(7)
    assert w.decision["cards"] == [0, 1, 3]
    pearl, opal = w.answers["pearl/bid"], w.answers["opal/bid"]
    w.answers |= {"pearl/bid": 0.1, "pearl/second": 0.1}
    w.pass_hours(9 * 24)
    assert w.decision["profile"] == OPAL["name"]
    w.answers |= {"pearl/bid": pearl, "pearl/second": pearl}
    w.answers |= {"opal/bid": opal / 9, "opal/second": opal / 9}
    while w.wait(HOUR)["profile"] == OPAL["name"]:
        pass
    assert w.wait(300)["profile"] == KRIG["name"]  # nothing is measured yet
    seen = {w.wait(HOUR)["profile"] for _ in range(20)}
    assert seen == {KRIG["name"]}


def test_a_card_nobody_lets_mine_is_not_weak():
    w = World()
    w.used = {1: "used"}
    w.run()
    w.pass_hours(30)
    assert w.decision["cards"] is None
    assert w.alerts == []


def test_starved_hours():
    w = slow(0.1, 5, starved=True)
    assert w.mining()
    assert w.alerts == []
    w.wait(HOUR, starved=True)
    assert w.mining()
    assert len(w.alerts) == 1
    assert "too little CPU" in w.alerts[0]
    w.pass_hours(5, starved=True)
    assert w.mining()
    w.wait(HOUR, starved=True)  # six that count
    assert not w.mining()


def test_a_normal_hour_ends_a_row_of_starved_ones():
    w = World()
    w.run()
    for _ in range(4):
        w.pass_hours(5, starved=True)
        w.wait(HOUR, starved=False)
    assert w.mining()
    assert w.alerts == []


def test_no_share_for_ten_minutes_restarts_that_card():
    w = World()
    w.run()
    w.pass_hours(1)
    w.quality[1] = 0.0
    assert w.wait(300)["restart"] == {}
    assert w.wait(300)["restart"] == {}  # exactly ten minutes
    first = w.wait(300)["restart"]
    assert list(first) == ["1"]
    assert w.wait(300)["restart"] == first
    assert w.wait(300)["restart"] == first
    again = w.wait(300)["restart"]
    assert again["1"] > first["1"]


def test_a_card_that_just_began_is_not_restarted():
    w = World()
    w.run()
    w.last_share[1] = w.now - DAY
    assert w.wait(300)["restart"] == {}


def test_a_silent_pool_restarts_nothing():
    w = World()
    w.run()
    w.pass_hours(1)
    w.down = {"pearl/account"}
    for _ in range(6):
        assert w.wait(300)["restart"] == {}


def test_a_used_card_is_not_restarted():
    w = World()
    w.run()
    w.used = {1: "used"}
    w.pass_hours(2)
    assert w.decision["restart"] == {}


def test_unknown_worker_name_alerts():
    w = World()
    w.extra_workers = {"rig<7>": Worker(1.0, 1.0, w.now - 2 * DAY)}
    w.run()
    assert w.alerts == []  # not any more
    w.extra_workers = {"rig<7>": Worker(1.0, 1.0, w.now)}
    w.pass_hours(20)
    assert len(w.alerts) == 1
    assert "rig" not in w.alerts[0]  # the name is somebody else's text


@pytest.mark.parametrize(("rejected", "alerts"), [(50, 0), (51, 1)])
def test_reject_rate_above_5_percent_alerts(rejected, alerts):
    w = World()
    w.accepted, w.rejected = 10_000, 9_000  # long ago
    w.run()
    w.cards = []
    w.accepted += 1000 - rejected
    w.rejected += rejected
    w.wait(HOUR)
    assert len(w.alerts) == alerts


def test_few_shares_say_nothing_about_the_reject_rate():
    w = World()
    w.accepted = 1000
    w.run()
    w.cards = []
    w.accepted, w.rejected = 1049, 50
    w.wait(HOUR)
    assert w.alerts == []
    w.accepted, w.rejected = 300, 100  # the pool has begun to count again
    w.wait(HOUR)
    assert w.alerts == []


def test_credited_nothing_while_the_pool_finds_blocks():
    w = World()
    w.earning = None
    w.pending = 0.5
    w.run()
    w.pass_hours(47)
    w.down = {"pearl/account"}
    w.wait(HOUR)
    assert w.mining()
    assert w.alerts == []
    w.down = set()
    w.pass_hours(1)
    assert not w.mining()
    assert len(w.alerts) == 1
    assert "48 hours" in w.alerts[0]
    w.wait(HOUR)  # a trial, judged by what it earns, not by its work
    assert len(w.decision["cards"]) == 1
    w.pass_hours(4)
    assert not w.mining()
    w.down = {"pearl/account"}  # the trial begins without a balance to compare with
    w.wait(HOUR)
    assert w.mining()
    w.down = set()
    w.pass_hours(5)
    assert not w.mining()
    w.earning = "credited"
    while not w.wait(HOUR)["profile"]:
        pass
    w.pass_hours(1)
    assert w.mining()
    assert w.decision["cards"] is None
    w.pass_hours(60)
    assert w.mining()
    assert len(w.alerts) == 1


def test_a_payout_of_last_week_is_no_income():
    w = World()
    w.earning = None
    w.payments = [Payment("aa11", w.now - 10 * HOUR, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.run()
    w.pass_hours(48)
    assert len(w.alerts) == 1


def test_a_trial_for_income_needs_mining():
    w = World()
    w.earning = None
    w.run()
    w.pass_hours(49)
    assert len(w.decision["cards"]) == 1
    w.used = dict.fromkeys(w.cards, "used")
    w.pass_hours(10)
    assert w.mining()  # there is nothing to judge yet
    w.used = {}
    w.pass_hours(4)
    assert not w.mining()


def test_a_trial_for_income_needs_good_work_too():
    w = World()
    w.earning = None
    w.run()
    w.pass_hours(49)
    assert len(w.decision["cards"]) == 1
    w.earning = "credited"
    w.quality = dict.fromkeys(w.cards, 0.1)
    assert w.wait(HOUR)["profile"] is None


def test_a_reward_that_is_still_pending_is_income():
    w = World()
    w.earning = "pending"
    w.run()
    w.pass_hours(60)
    assert w.alerts == []


def test_a_pool_that_finds_nothing_owes_nothing():
    w = World()
    w.earning, w.blocks = None, False
    w.run()
    w.pass_hours(60)
    assert w.alerts == []


@pytest.mark.parametrize(("hours", "alerts"), [(2, 0), (23, 0), (24, 1)])
def test_income_needs_a_day_of_work_within_two(hours, alerts):
    w = World()
    w.earning = None
    w.run()
    w.pass_hours(hours)
    w.used = dict.fromkeys(w.cards, "used")
    w.pass_hours(60 - hours)
    assert len(w.alerts) == alerts


def test_income_is_looked_at_after_a_day_of_the_same_profile():
    w = World(OPAL, KRIG)
    w.earning = None
    w.run()
    w.pass_hours(45)
    w.answers["opal/sells"] = False
    w.pass_hours(10)
    assert w.decision["profile"] == KRIG["name"]
    assert w.alerts == []


def test_a_payout_is_no_missing_income():
    w = World()
    w.earning = None
    w.credited = 6.0
    w.run()
    w.pass_hours(30)
    w.credited = 0.5
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.pass_hours(10)
    w.credited = 1.0  # half a coin earned
    w.pass_hours(1)
    w.payments = []  # the pool shows only the newest
    w.pass_hours(29)
    assert w.mining()
    assert w.alerts == []


# --- what else could be mined


def ranked(w, *days):
    """Lets the days pass, each with what one or two sites say on it (None: nothing)."""
    for sites in days:
        if sites is None:
            w.down = {"rankings"}
        else:
            sites = sites if isinstance(sites, list) else [sites, sites]
            w.answers["rankings"] = {str(n): site for n, site in enumerate(sites)}
            w.down = set()
        w.run() if w.decision is None else w.pass_hours(24)


LEAD = {"pearl": 2.0, "onyx": 2.31, "opal": 2.29}
EQUAL = {"pearl": 2.0, "onyx": 2.0}


def test_newcomer_after_three_days():
    w = World()
    ranked(w, LEAD, LEAD)
    assert w.alerts == []
    ranked(w, LEAD)
    assert len(w.alerts) == 1
    assert "onyx" in w.alerts[0]
    ranked(w, LEAD, LEAD)
    assert len(w.alerts) == 1


def test_rankings_from_a_time_to_come():
    w = World()
    ranked(w, LEAD, LEAD)
    w.down = {"rankings"}
    w.now -= 30 * HOUR
    for _ in range(4):
        w.wait(HOUR)
    assert w.alerts == []
    assert "Infinity" not in json.dumps(w.memory)


def test_three_answers_on_one_day_are_one_day():
    w = World()
    w.down = {"rankings"}
    for _ in range(20):
        w.read["rankings"] = ({"a": LEAD, "b": LEAD}, w.now + HOUR)
        w.wait(HOUR)
    assert w.alerts == []


@pytest.mark.parametrize("between", [[EQUAL], [None, None], [None, None, None]])
def test_a_day_without_the_lead_starts_the_count_again(between):
    w = World()
    ranked(w, LEAD, LEAD, *between, LEAD, LEAD)
    assert w.alerts == []
    ranked(w, LEAD)
    assert len(w.alerts) == 1


@pytest.mark.parametrize(
    "sites",
    [
        [{"pearl": 2.0, "onyx": 9.0}, {"pearl": 2.0, "onyx": 2.2}],
        [{"pearl": 2.0, "onyx": 9.0}, {"pearl": 2.0}],
        [{"pearl": 2.0, "onyx": 9.0}, {"onyx": 9.0}],
    ],
)
def test_no_newcomer_unless_both_sites_agree(sites):
    w = World()
    ranked(w, *[sites] * 5)
    assert w.alerts == []


def test_newcomers_are_compared_with_zero_while_nothing_runs():
    w = World(KRIG, OPAL)
    w.answers |= {"pearl/sells": False, "opal/sells": False}
    sites = {"pearl": 2.0, "opal": 1.0, "onyx": 0.3, "agate": 0.2, "zero": 0.0}
    ranked(w, *[sites] * 3)
    assert len(w.alerts) == 2
    assert "onyx" in w.alerts[1]  # the best that is not installed
    ranked(w, *[{"pearl": 2.0, "zero": 0.0}] * 4)
    assert len(w.alerts) == 2


# --- leaving a coin


def leave(balance=4.0, pearl=KRIG) -> World:
    """Pearl's bids collapse, opal runs, and `balance` is left at Pearl's pool."""
    w = World(OPAL, pearl)
    w.answers |= {"pearl/bid": 0.1, "pearl/second": 0.1}
    workers = {"w0": Worker(0.0, 1e18, w.now)}
    w.others["pearl"] = Account(5.0, balance, 0.0, 9, 0, workers, [])
    assert w.run()["profile"] == OPAL["name"]
    return w


def change(w, **account):
    w.others["pearl"] = replace(w.others["pearl"], **account)


def one_day_later(w) -> dict:
    w.pass_hours(25)
    return w.memory["leftovers"].get("pearl")


def test_a_leftover_names_the_threshold_to_set_by_hand():
    w = leave()
    assert w.memory["leftovers"] == {}
    left = one_day_later(w)
    assert left["balance"] == 4.0
    assert left["normal"] == 5.0
    assert left["expires"] is None
    assert left["flush"] == {"threshold": 3.99, "until": w.now + 600}
    assert "3.99" in left["text"]
    assert "once they are paid" in left["text"]
    assert "5" in left["text"]


@pytest.mark.parametrize(
    "case",
    ["balance", "address", "deposits", "minimum", "unpaid", "first", "old", "pool"],
)
def test_no_flush_unless_everything_is_right(case):
    # The threshold is a little lower than the balance, and it is what counts.
    w = leave(balance=3.305 if case == "balance" else 4.0)
    if case == "address":
        w.answers["pearl/address"] = False
    if case == "deposits":
        w.answers["pearl/deposits"] = False
    if case == "minimum":
        w.answers["pearl/minimum"] = 3.5  # 4 are enough for that, but 5 no threshold
    if case == "unpaid":  # not confirmed yet
        change(w, payments=[Payment("aa11", w.now + DAY, 6.0)])
    if case == "first":
        w.first("pearl", "mining")
    if case == "old":
        w.down = {"pearl/address"}
        w.read["pearl/address"] = (True, w.now + DAY)
    if case == "pool":
        w.down = {"pearl/pool"}
        w.read["pearl/pool"] = (w.answers["pearl/pool"], w.now + DAY)
    left = one_day_later(w)
    assert left["balance"] > 0
    assert left["flush"] is None


def test_a_payout_lost_at_the_former_address_does_not_hold_the_rest_back():
    w = leave()
    key = first_key(KRIG, "prl1testaddressb")
    w.memory["sent"]["pearl"]["aa11"] = [w.now - 9 * DAY, 6.0, key, 0.0]
    assert one_day_later(w)["flush"]


def test_a_payout_that_has_arrived_does_not_hold_the_rest_back():
    w = leave()
    change(w, payments=[Payment("aa11", w.now, 6.0)])
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    assert one_day_later(w)["flush"]


def test_what_is_left_of_a_coin_whose_workers_the_pool_has_dropped():
    w = leave()
    change(w, workers={}, pending=0.5)
    w.wait(300)
    left = w.memory["leftovers"]["pearl"]
    assert left["balance"] == 4.5
    assert left["last_share"] == w.now
    assert left["flush"]["threshold"] == 3.99  # what is pending is not paid out
    assert w.memory["leftovers"].keys() == {"pearl"}


def test_a_threshold_that_is_still_lowered_keeps_the_coin_out():
    w = leave()
    change(w, threshold=10.0)
    left = one_day_later(w)
    assert left["normal"] == 10.0
    # good enough for the exchange, but not what it was
    change(w, threshold=6.0, credited=0.0)
    w.wait(300)
    w.pass_hours(1)
    left = w.memory["leftovers"]["pearl"]  # stays until it is set back
    assert "10" in left["text"]
    assert left["flush"] is None
    w.answers |= {"pearl/bid": 9.0, "pearl/second": 9.0, "opal/sells": False}
    assert w.wait(300)["profile"] is None
    assert "back to 10" in w.decision["why"]
    change(w, threshold=10.0)
    assert w.wait(300)["profile"] == KRIG["name"]
    assert w.memory["leftovers"] == {}


def collect(case) -> World:
    """10 is the normal threshold; the owner has just been told how to collect 7."""
    w = leave(balance=7.0)
    change(w, threshold=10.0)
    assert one_day_later(w)["flush"]["threshold"] == 6.99
    better = {"pearl/bid": 9.0, "pearl/second": 9.0, "opal/sells": False}
    if case == "chosen at once":
        w.answers |= better
    return w


def test_a_coin_chosen_while_its_rest_is_being_collected():
    w = collect("chosen at once")
    assert w.wait(300)["profile"] == KRIG["name"]
    assert w.memory["leftovers"]["pearl"]["flush"] is None
    change(w, threshold=6.99)  # which the exchange would take
    assert w.wait(300)["profile"] is None
    assert "back to 10" in w.decision["why"]
    change(w, threshold=10.0)
    assert w.wait(300)["profile"] == KRIG["name"]
    assert w.wait(300)["profile"] == KRIG["name"]
    assert w.memory["leftovers"] == {}


def test_a_rest_that_is_paid_is_no_rest():
    w = collect("later")
    w.pass_hours(1)
    change(w, credited=0.0)
    w.pass_hours(1)
    assert w.memory["leftovers"] == {}


def test_the_normal_threshold_is_kept_in_mind_while_the_pool_is_silent():
    w = collect("chosen at once")
    assert w.wait(300)["profile"] == KRIG["name"]
    w.down = {"pearl/account"}
    w.pass_hours(1)
    change(w, threshold=6.99)
    w.down = set()
    assert w.wait(300)["profile"] is None
    assert "back to 10" in w.decision["why"]


def test_only_an_answer_from_after_the_ten_minutes_settles_it():
    w = collect("chosen at once")
    assert w.wait(300)["profile"] == KRIG["name"]
    w.down = {"pearl/account"}
    w.wait(300)
    w.wait(300)  # the last answer is ten minutes old, the offer has just ended
    change(w, threshold=6.99)
    w.down = set()
    assert w.wait(300)["profile"] is None
    assert "back to 10" in w.decision["why"]


def test_a_coin_with_a_rest_needs_a_new_look_at_its_threshold():
    w = collect("later")
    w.down = {"pearl/account"}
    w.answers |= {"pearl/bid": 9.0, "pearl/second": 9.0, "opal/sells": False}
    w.pass_hours(1)
    assert not w.mining()
    w.down = set()
    assert w.wait(300)["profile"] == KRIG["name"]


@pytest.mark.parametrize("source", ["account", "address", "deposits", "pool"])
def test_only_this_runs_answers_allow_a_rest_to_be_collected(source):
    w = collect("later")
    w.down = {f"pearl/{source}"}
    w.wait(300)
    assert w.memory["leftovers"]["pearl"]["flush"] is None


def test_a_leftover_alerts_although_the_pool_is_silent():
    w = leave(balance=2.0)
    began = one_day_later(w)["last_share"]
    w.down = {"pearl/account"}
    w.now = began + 31 * DAY
    w.run()
    assert len([text for text in w.alerts if "left" in text]) == 1


def test_leftover_listed_and_alerted_before_expiry(monkeypatch):
    monkeypatch.setitem(market.POOL_KEEPS_DAYS, "luckypool", 90)
    w = leave(balance=2.0)
    left = one_day_later(w)
    began = left["last_share"]
    assert left["expires"] == began + 90 * DAY
    for days, alerts in ((75, 0), (76, 1), (80, 1)):
        w.now = began + days * DAY + 1
        w.run()
        assert len([text for text in w.alerts if "left" in text]) == alerts
    assert "90 days" in w.alerts[-1]


def test_a_leftover_of_unknown_expiry_alerts_after_30_days():
    w = leave(balance=2.0)
    began = one_day_later(w)["last_share"]
    change(w, workers={})  # the pool drops them first
    for days, alerts in ((29, 0), (30, 1), (40, 1)):
        w.now = began + days * DAY
        w.run()
        assert len([text for text in w.alerts if "left" in text]) == alerts


def test_a_coin_that_runs_leaves_nothing():
    w = World()
    w.used = dict.fromkeys(w.cards, "used")  # research has all cards for days
    w.last_share = dict.fromkeys(w.cards, w.now)
    w.run()
    w.pass_hours(50)
    assert w.memory["leftovers"] == {}


# --- recovery: a bad answer pauses, a good one brings the profile back


def late_payout(w):
    w.payments = [Payment("aa11", w.now - 25 * HOUR, 6.0)]


def all_down(w):
    w.run()
    w.down = {"*"}
    w.pass_hours(25)


def set_answers(**answers):
    return lambda w: w.answers.update(
        {f"pearl/{name}": value for name, value in answers.items()}
    )


def closed_for_seven_hours(w):
    set_answers(deposits=False)(w)
    w.run()
    w.pass_hours(7)


def no_price_at_all(w):
    w.run()
    w.down = {f"{coin}/bid" for coin in w.coins}
    w.pass_hours(25)


RECOVERY = {
    "raised minimum": (set_answers(minimum=4.0), set_answers(minimum=3.0), "threshold"),
    "lowered threshold": (
        lambda w: setattr(w, "threshold", 1.0),
        lambda w: setattr(w, "threshold", 5.0),
        "threshold",
    ),
    "changed address": (
        set_answers(address=False),
        set_answers(address=True),
        "address",
    ),
    "suspended deposits": (
        closed_for_seven_hours,
        set_answers(deposits=True),
        "deposits",
    ),
    "stale data": (all_down, lambda w: w.down.clear(), "24 hours"),
    "late payout": (
        late_payout,
        set_answers(arrived={"aa11": (6.0, "success")}),
        "payout",
    ),
    "no eligible profile": (
        no_price_at_all,
        lambda w: w.down.discard("opal/bid"),
        "price",
    ),
}


@pytest.mark.parametrize("case", RECOVERY)
def test_recovery(case):
    bad, good, word = RECOVERY[case]
    w = World(KRIG, OPAL) if case == "no eligible profile" else World()
    assert w.run()["profile"] == KRIG["name"]
    w.wait(300)
    bad(w)
    assert w.wait(300)["profile"] is None
    assert word in w.decision["why"]
    assert not w.wait(300)["profile"]
    good(w)
    expected = OPAL["name"] if case == "no eligible profile" else KRIG["name"]
    assert w.wait(300)["profile"] == expected
    w.pass_hours(2)
    assert w.decision["profile"] == expected
    assert len(w.alerts) == 1


def test_outage_of_30_hours():
    w = World()
    w.run()
    w.pass_hours(2)
    w.down = {"*"}
    seen = [w.wait(HOUR)["profile"] for _ in range(30)]
    assert seen == [KRIG["name"]] * 23 + [None] * 7
    assert len(w.alerts) == 1
    w.down = set()
    assert w.wait(300)["profile"] == KRIG["name"]
    assert len(w.alerts) == 1


@pytest.mark.parametrize("jump", [-400 * DAY, 400 * DAY])
def test_a_clock_that_steps(jump):
    w = World()
    w.run()
    w.pass_hours(3)
    w.now += jump
    w.last_share = dict.fromkeys(w.cards, w.now)
    w.used = {}
    given = w.run()
    assert given["until"] == w.now + 3 * HOUR
    assert given["profile"] == KRIG["name"]  # everything has just been read again
    w.pass_hours(10)
    assert w.mining()
    assert w.alerts == []
    assert abs(w.memory["samples"][-1]["time"] - w.now) <= 1


def test_a_clock_set_back_makes_no_answer_new_again():
    w = World()
    w.run()
    w.pass_hours(2)
    w.down = {"*"}
    w.now -= 23 * HOUR
    assert w.run()["profile"] is None
    assert w.pass_hours(22)["profile"] is None


def test_a_payout_right_after_the_clock_was_set_back():
    w = World()
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    w.down = {"pearl/bid"}
    w.now -= HOUR
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.run()
    (row,) = w.memory["payouts"]
    assert (row["usd_bid"], row["bid_time"]) == ("", "")


def test_a_clock_set_back_leaves_a_no_a_no():
    w = World()
    w.answers["pearl/sells"] = False
    w.run()
    w.down = {"pearl/sells"}
    w.now -= 2 * HOUR
    assert w.run()["profile"] is None
    assert "sale" in w.decision["why"]


@pytest.mark.parametrize(("hours", "goes_on"), [(3, True), (4, False)])
def test_only_what_ran_until_now_may_use_old_answers(hours, goes_on):
    w = World()
    w.run()
    w.down = {"pearl/bid"}
    w.now += hours * HOUR  # without a run, so the last decision has run out after 3
    assert bool(w.run()["profile"]) == goes_on


def test_restart_numbers_only_grow():
    w = World()
    w.run()
    w.pass_hours(1)
    w.quality[1] = 0.0
    w.pass_hours(1)
    first = w.decision["restart"]["1"]
    w.now -= 40 * HOUR
    w.run()
    w.pass_hours(2)
    assert w.decision["restart"]["1"] > first


# --- files and sites


class FakeKraken:
    def __init__(self, web):
        self.web = web

    def minimum(self, asset):
        return self.web.ask("minimum", asset)

    def address_ok(self, asset, address):
        return self.web.ask("address", asset, address)

    def arrived(self, asset, since):
        return self.web.ask("arrived", asset, since)


class Web:
    """Stands in for every reader in sources.py and kraken.py."""

    READERS = {
        "luckypool": "pool",
        "luckypool_account": "account",
        "own_address": "own",
        "kraken_bid": "bid",
        "coinbase_bid": "second",
        "kraken_can_sell": "sells",
        "kraken_deposits_ok": "deposits",
        "kraken_depth_usd": "depth",
        "pearl_fork_height": "fork",
        "rankings": "rankings",
    }

    def __init__(self, monkeypatch):
        self.asked = []
        self.key = True
        self.answers = {
            name.partition("/")[2] or name: answer
            for name, answer in World().facts().items()
            for answer in [answer[0]]
        } | {"own": "9.9.9.9"}
        for reader, name in self.READERS.items():
            monkeypatch.setattr(
                sources, reader, lambda *args, name=name: self.ask(name, *args)
            )
        monkeypatch.setattr(market.Kraken, "from_credentials", self.kraken)

    def kraken(self):
        if self.key == "damaged":
            raise Missing("the Kraken credential: not understood")
        return FakeKraken(self) if self.key else None

    def ask(self, name, *args):
        self.asked.append((name, *args))
        answer = self.answers[name]
        if answer is Missing:
            raise Missing(f"{name}: no answer")
        return answer() if callable(answer) else answer

    def names(self):
        names = [name for name, *_ in self.asked]
        self.asked.clear()
        return names


class Machine:
    """The files of an installed host below a temporary root."""

    def __init__(self, root: Path, web: Web):
        self.root, self.web, self.now = root, web, START
        self.state = root / "var/lib/wangcoin"
        self.money = self.state / "money"
        self.money.mkdir(parents=True)
        for n in range(4):
            self.write(f"var/lib/wangcoin/cards/{n}", "")
        self.write("opt/wangcoin/profiles/pearl-krig/profile.json", json.dumps(KRIG))
        fake = {"name": "fake", "coin": None, "miner": None}
        self.write("opt/wangcoin/profiles/fake/profile.json", json.dumps(fake))
        self.write("etc/wangcoin/payout/pearl.json", json.dumps(RECORD))
        rates = {KRIG["name"]: {"hs": HS, "rel_sd": 0.02, "when": START}}
        self.write("var/lib/wangcoin/state/rates.json", json.dumps(rates))

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def run(self, after=0):
        self.now += after
        if self.web.answers["pool"] is not Missing:
            self.web.answers["pool"] = replace(POOL, last_block=self.now)
        given = run(self.root, self.now)
        assert given == self.json("decision.json")
        return given

    def json(self, name):
        return json.loads((self.money / name).read_text())

    def payouts(self):
        with (self.money / "payouts.csv").open(newline="") as file:
            return list(csv.DictReader(file))

    def normal(self):
        first = asdict(First("normal", seen=True))
        key = first_key(KRIG, ADDRESS)
        (self.money / "first.json").write_text(json.dumps({key: first}))


@pytest.fixture
def web(monkeypatch):
    return Web(monkeypatch)


@pytest.fixture
def machine(tmp_path, web):
    return Machine(tmp_path, web)


def test_a_run_from_nothing(machine):
    given = machine.run()
    assert (given["profile"], given["cards"]) == (KRIG["name"], None)
    assert given["alerts"] == []
    assert {file.name for file in machine.money.iterdir()} == {
        "decision.json",
        "first.json",
        "leftovers.json",
        "memory.json",
        "own-addresses",
        "samples.jsonl",
    }
    for file in machine.money.iterdir():
        assert ADDRESS not in file.read_text()
        assert file.stat().st_mode & 0o777 == 0o644


def test_own_addresses(machine, web):
    file = machine.money / "own-addresses"
    machine.run()
    assert file.read_text() == "9.9.9.9\n"
    web.answers["own"] = Missing
    before = file.stat().st_mtime_ns
    machine.run(300)
    assert file.stat().st_mtime_ns == before
    web.answers["own"] = "8.8.8.8"
    machine.run(300)
    assert file.read_text() == "8.8.8.8\n"
    assert "8.8.8.8" not in (machine.money / "memory.json").read_text()


def test_memory_lasts_from_run_to_run(machine, web):
    machine.run()
    samples = machine.money / "samples.jsonl"
    for _ in range(3):
        machine.run(300)
    assert len(samples.read_text().splitlines()) == 4  # until the first is confirmed
    for name in web.answers:
        web.answers[name] = Missing
    web.answers["own"] = "9.9.9.9"
    assert machine.run(1500)["profile"] == KRIG["name"]
    assert machine.run(600)["profile"] is None  # blind before the first payout
    assert json.loads(samples.read_text().splitlines()[0])["time"] == START


def test_samples_are_hourly_once_payouts_arrive(machine):
    machine.normal()
    for _ in range(24):
        machine.run(300)
    times = [
        json.loads(line)["time"] - START
        for line in (machine.money / "samples.jsonl").read_text().splitlines()
    ]
    assert times == [300, HOUR, 2 * HOUR]


def test_a_sample_holds_what_the_benchmark_report_needs(machine, web):
    web.answers["account"] = replace(
        LISTED, pending=2.0, accepted=7, workers={"w0": Worker(1.0, 5e15, START - 9)}
    )
    machine.run()
    sample = json.loads((machine.money / "samples.jsonl").read_text())
    seen = sample["coins"]["pearl"]
    assert (seen["credited"], seen["pending"]) == (1.0, 2.0)
    assert (seen["accepted"], seen["rejected"]) == (7, 0)
    assert seen["hashes"] == {"w0": 5e15}
    assert sample["ran"] == {"profile": None, "since": 0.0, "bench": False}
    machine.run(300)
    last = (machine.money / "samples.jsonl").read_text().splitlines()[-1]
    ran = {"profile": KRIG["name"], "since": START, "bench": False}
    assert json.loads(last)["ran"] == ran


def test_payouts_csv(machine, web):
    machine.normal()
    paid = replace(LISTED, payments=[Payment("aa11", START - 60, 6.00000001)])
    web.answers |= {"account": paid, "arrived": {"aa11": (6.0, "pending")}}
    machine.run()
    machine.run(300)
    assert not (machine.money / "payouts.csv").exists()
    web.answers["arrived"] = {"aa11": (6.0, "settled"), "zz": (9.0, "settled")}
    machine.run(300)
    row = {
        "time": "2027-01-15T08:12:00Z",
        "coin": "pearl",
        "amount": "6.0",
        "txid": "aa11",
        "usd_bid": "1.5",
        "bid_time": "2027-01-15T08:12:00Z",
    }
    assert machine.payouts() == [row]
    machine.run(300)
    (machine.money / "memory.json").unlink()
    machine.run(300)
    assert machine.payouts() == [row]
    more = [Payment(name, machine.now, 5.5) for name in ("bb22", "cc33")]
    web.answers["account"] = replace(paid, payments=[*paid.payments, *more])
    web.answers["arrived"] = {name: (5.5, "success") for name in ("bb22", "cc33")}
    web.answers["bid"] = Missing
    machine.run(300)
    machine.run(300)
    assert [row["txid"] for row in machine.payouts()] == ["aa11", "bb22", "cc33"]
    assert machine.payouts()[2]["usd_bid"] == "1.5"
    assert machine.payouts()[2]["bid_time"] == "2027-01-15T08:22:00Z"


def test_a_payout_without_any_price_still_has_its_line(machine, web):
    web.answers |= {
        "bid": Missing,
        "account": replace(LISTED, payments=[Payment("aa11", START - 60, 6.0)]),
        "arrived": {"aa11": (6.0, "settled")},
    }
    machine.run()
    machine.run(300)
    (row,) = machine.payouts()
    assert (row["txid"], row["usd_bid"], row["bid_time"]) == ("aa11", "", "")


@pytest.mark.parametrize(
    "line", ["2027-01-15T00:00:00Z,pearl,6.0,aa11,,\n", ",pearl,,aa11\n"]
)
def test_a_payout_entered_by_hand_ends_the_pause(machine, web, line):
    machine.normal()
    paid = replace(LISTED, payments=[Payment("aa11", START - 2 * DAY, 6.0)])
    web.answers |= {"account": paid, "arrived": {"aa11": (5.0, "failed")}}
    machine.run()
    assert machine.run(300)["profile"] is None
    head = "time,coin,amount,txid,usd_bid,bid_time\n"
    (machine.money / "payouts.csv").write_text(head + line)
    assert machine.run(300)["profile"]


def test_a_line_that_is_no_csv_does_not_stop_the_job(machine, web):
    machine.normal()
    head = "time,coin,amount,txid,usd_bid,bid_time\n"
    good = "2027-01-15T00:00:00Z,pearl,6.0,aa11,,\n"
    bad = '"2027-01-15T00:00:00Z,pearl,6.0,bb22,,\n' + "x" * 200_000 + "\n\n"
    (machine.money / "payouts.csv").write_text(head + bad + good)
    machine.run()
    assert machine.run(300)["profile"] == KRIG["name"]
    rows = market.booked(machine.money / "payouts.csv")
    assert [row["txid"] for row in rows] == ["aa11"]


def test_what_is_asked_and_how_often(machine, web):
    machine.normal()
    machine.run()
    every = {"pool", "account", "own", "bid", "second"}
    hourly = {"sells", "deposits", "depth", "minimum", "address"}
    assert sorted(web.names()) == sorted(every | hourly | {"fork", "rankings"})
    machine.run(300)
    assert sorted(web.names()) == sorted(every)
    machine.run(3300)
    assert sorted(web.names()) == sorted(every | hourly)
    machine.run(DAY)
    assert {"fork", "rankings"} < set(web.names())


def test_a_leftover_is_looked_at_in_every_run(machine, web):
    machine.normal()
    web.answers["sells"] = False
    web.answers["account"] = replace(LISTED, credited=4.0)
    machine.run()
    machine.run(300)
    web.names()
    left = [machine.run(300) and machine.json("leftovers.json")["pearl"]["flush"]]
    left.append(machine.run(300) and machine.json("leftovers.json")["pearl"]["flush"])
    assert [flush["until"] - machine.now for flush in left] == [300, 600]
    names = web.names()
    assert names.count("address") == names.count("deposits") == 2
    assert names.count("sells") == 0


def test_an_open_payout_is_asked_for_without_a_payout_record(machine, web):
    machine.normal()
    paid = [Payment("aa11", START, 6.0)]
    web.answers["account"] = replace(LISTED, payments=paid)
    machine.run()
    (machine.root / "etc/wangcoin/payout/pearl.json").unlink()
    web.names()
    machine.run(300)
    assert "arrived" in web.names()


def test_a_run_without_a_payout_record(machine, web):
    (machine.root / "etc/wangcoin/payout/pearl.json").unlink()
    assert machine.run()["profile"] is None
    assert not {"account", "minimum", "address"} & set(web.names())


def test_a_payout_record_that_goes_away(machine, web):
    web.answers["account"] = None
    machine.now = NOON + HOUR - 300
    assert machine.run()["profile"]
    (machine.root / "etc/wangcoin/payout/pearl.json").unlink()
    given = machine.run(300)  # takes a sample, and the last answer is not old
    assert given["profile"] is None
    assert "no payout record" in given["why"]


def test_failed_questions_are_asked_again_soon_but_not_at_once(machine, web):
    machine.normal()
    web.answers |= {"rankings": Missing, "sells": Missing}
    machine.run()
    web.names()
    machine.run(300)
    names = web.names()
    assert "sells" in names
    assert "rankings" not in names
    machine.run(3300)
    assert "rankings" in web.names()


def test_the_exchange_is_asked_for_the_days_before_the_oldest_open_payout(machine, web):
    machine.normal()
    old, new = START - 5 * DAY, START - 60
    paid = [Payment("bb", new, 6.0), Payment("aa", old, 6.0)]
    web.answers |= {"account": replace(LISTED, payments=paid)}
    web.answers["arrived"] = {"aa": (6.0, "settled")}
    machine.run()
    web.asked.clear()
    machine.run(300)
    assert ("arrived", "PEARL", old - DAY) in web.asked
    web.asked.clear()
    machine.run(300)
    assert ("arrived", "PEARL", new - DAY) in web.asked


def test_a_fork_height_may_be_taken_back(machine, web):
    machine.normal()
    web.answers["fork"] = 1
    assert machine.run()["profile"] is None
    web.answers["fork"] = None
    assert machine.run(DAY)["profile"]


def test_an_address_the_pool_forgets_keeps_its_last_answer(machine, web):
    machine.normal()
    machine.run()
    web.answers["account"] = None
    assert machine.run(300)["profile"]  # a missing answer, for up to a day
    assert machine.run(DAY)["profile"] is None


def test_answers_from_after_a_clock_was_set_back(machine, web):
    machine.normal()
    machine.run()
    for name in web.answers:
        web.answers[name] = Missing
    assert machine.run(-23 * HOUR)["profile"] is None
    machine.now += 20 * HOUR
    assert machine.run()["profile"] is None


def test_a_new_address_starts_from_the_beginning(machine, web):
    machine.normal()
    assert machine.run()["cards"] is None
    record = json.dumps(RECORD | {"address": "prl1testaddressb"})
    machine.write("etc/wangcoin/payout/pearl.json", record)
    web.answers |= {"account": Missing, "address": Missing}
    assert machine.run(300)["profile"] is None  # the old answers were another's
    web.answers |= {"account": None, "address": True}
    assert machine.run(300)["profile"]
    assert len(machine.json("first.json")) == 2


def move(w, address="prl1testaddressb"):
    """The owner has another address at the exchange; the pool does not know it yet."""
    w.answers["pearl/record"] = w.answers["pearl/record"] | {"address": address}
    w.payments, w.known, w.credited = [], False, 0.0
    w.hashes = dict.fromkeys(w.cards, 0.0)


def test_a_payout_to_the_former_address_is_still_followed():
    w = World()
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    move(w)
    w.known = True
    assert w.pass_hours(25)["profile"]  # it does not stop the new address
    assert len([text for text in w.alerts if "payout" in text]) == 1
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.wait(300)
    assert [row["txid"] for row in w.memory["payouts"]] == ["aa11"]
    assert w.state_of(ADDRESS) == "normal"


def test_a_first_payout_that_arrives_at_the_former_address_ends_its_wait():
    w = World(normal=False)
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.run()
    assert w.state_of(ADDRESS) == "confirming"
    move(w)
    w.wait(300)
    assert w.state_of(ADDRESS) == "confirming"
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.wait(300)
    assert w.state_of(ADDRESS) == "normal"


def test_an_arrival_ends_no_wait_of_another_coin():
    w = World(KRIG, OPAL)
    w.first("opal", "confirming", txid="aa11")
    w.payments = [Payment("aa11", w.now, 6.0)]
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.run()
    w.wait(300)
    assert [row["coin"] for row in w.memory["payouts"]] == ["pearl"]
    assert w.memory["first"][first_key(OPAL, ADDRESS)]["state"] == "confirming"


def test_a_new_address_is_not_judged_by_the_work_of_the_former_one():
    w = slow(0.1, 5)
    move(w)
    w.quality = dict.fromkeys(w.cards, 1.0)
    w.known = True
    assert w.pass_hours(20)["profile"]
    assert not any("credited" in text for text in w.alerts)
    w = slow(0.1, 6)
    assert not w.mining()
    move(w)
    assert w.wait(300)["profile"]


def test_another_coins_new_address_changes_nothing_for_the_running_one():
    w = World(KRIG, OPAL)
    w.answers |= {"opal/bid": 1.8, "opal/second": 1.8, "opal/sells": False}
    w.run()
    w.pass_hours(2)
    w.answers["opal/sells"] = True
    w.answers["opal/record"] |= {"address": "prl1testaddressb"}
    assert w.wait(300)["profile"] == KRIG["name"]
    assert w.pass_hours(20)["profile"] == KRIG["name"]
    assert w.pass_hours(3)["profile"] == OPAL["name"]


def test_a_new_address_keeps_the_history_of_the_price():
    w = World(KRIG, OPAL)
    w.answers |= {"opal/bid": 1.0, "opal/second": 1.0}
    w.run()
    w.pass_hours(20)
    w.answers["opal/record"] |= {"address": "prl1testaddressb"}
    w.answers |= {"opal/bid": 3.0, "opal/second": 3.0}
    assert w.pass_hours(5)["profile"] == KRIG["name"]


def test_what_is_left_at_the_former_address_is_listed_and_alerted_once():
    w = World()
    w.credited = 0.0
    w.run()
    w.credited, w.pending = 3.0, 1.0
    w.wait(300)  # after the sample of this hour
    move(w)
    w.pending, w.known = 0.0, True
    w.pass_hours(30)
    assert w.mining()
    (text,) = w.alerts
    assert "4" in text
    assert "former address" in text
    ((name, left),) = w.memory["leftovers"].items()
    assert name == first_key(KRIG, ADDRESS)
    assert left["balance"] == pytest.approx(4.0, abs=0.1)
    assert left.keys() == {
        *("balance", "last_share", "expires", "normal", "flush", "offered", "text")
    }


def test_a_new_address_starts_with_new_counters():
    w = World()
    w.run()
    w.pass_hours(2)
    assert len(w.memory["samples"][-1]["coins"]["pearl"]["hashes"]) == 4
    move(w)
    w.used = dict.fromkeys(w.cards, "used")
    w.pass_hours(2)
    assert w.memory["samples"][-1]["coins"]["pearl"]["hashes"] == {}


def test_a_new_address_does_not_owe_the_balance_of_the_former_one():
    w = World()
    w.credited = 4.0
    w.run()
    w.pass_hours(20)
    move(w)
    w.known = True
    w.pass_hours(47)
    assert w.mining()
    assert not any("48 hours" in text for text in w.alerts)


def test_a_new_address_inherits_nothing(machine, web):
    machine.normal()
    machine.run()
    left = {"balance": 4.0, "last_share": 1.0, "normal": 10.0, "offered": 0}
    left |= {"flush": None, "expires": None, "text": ""}
    (machine.money / "leftovers.json").write_text(json.dumps({"pearl": left}))
    record = json.dumps(RECORD | {"address": "prl1testaddressb"})
    machine.write("etc/wangcoin/payout/pearl.json", record)
    assert machine.run(300)["profile"]
    assert "pearl" not in machine.json("leftovers.json")
    assert machine.json("memory.json")["running"]["since"] == machine.now


@pytest.mark.parametrize("key", [False, "damaged"])
def test_a_run_without_a_usable_key(machine, web, key):
    machine.normal()
    paid = [Payment("aa11", START, 6.0)]
    web.answers["account"] = replace(LISTED, payments=paid)
    web.key = key
    machine.run(-300)
    given = machine.run(300)
    assert given["profile"] is None
    assert len(given["alerts"]) == 1
    assert not {"minimum", "address", "arrived"} & set(web.names())
    web.key = True
    assert machine.run(300)["profile"]


def test_a_site_that_hangs_does_not_hold_up_the_run(machine, web, monkeypatch):
    machine.normal()
    machine.run()
    monkeypatch.setattr(market, "LIMIT_S", 0.5)
    never = threading.Event()
    web.answers["account"] = lambda: never.wait(30)
    web.answers["bid"] = lambda: never.wait(0.1) or 1.52
    assert machine.run(300)["profile"]
    kept = machine.json("memory.json")["answers"]
    assert kept["pearl/bid"]["value"] == 1.52  # another site
    assert kept["pearl/account"]["at"] == START
    never.set()


@pytest.fixture
def doing(monkeypatch):
    """What each run is told that the cards do, from the controller's status.json."""
    seen, real = [], market.decide

    def decide(facts, *more):
        seen.append(facts["doing"][0])
        return real(facts, *more)

    monkeypatch.setattr(market, "decide", decide)
    return seen


def test_the_controllers_files(machine, doing):
    machine.normal()
    machine.run()
    hours = [
        {"hour": START - 120, "minor": n, "mining_s": 3480, "starved": False}
        for n in range(4)
    ]
    text = "".join(json.dumps(line) + "\n" for line in hours)
    machine.write("var/lib/wangcoin/state/hours.jsonl", text + '{"hour": 18')
    cards = {str(n): {"doing": "used" if n == 0 else "off"} for n in range(4)}
    status = {"time": machine.now + HOUR, "cards": cards}
    machine.write("var/lib/wangcoin/state/status.json", json.dumps(status))
    machine.run(HOUR)
    assert doing[-1] == {0: "used", 1: "off", 2: "off", 3: "off"}
    machine.run(300)
    assert doing[-1] == {}  # status.json is five minutes old


def test_poor_work_from_the_files(machine, web):
    machine.normal()
    lines = ""
    for hour in range(7):
        counters = {f"w{n}": Worker(0, hour * 1e17, machine.now) for n in range(4)}
        web.answers["account"] = replace(LISTED, workers=counters)
        given = machine.run(HOUR if hour else 0)
        assert (given["profile"] is None) == (hour == 6)
        for n in range(4):
            line = {"hour": START - 120 + hour * HOUR, "minor": n, "mining_s": 3600}
            lines += json.dumps(line | {"starved": False}) + "\n"
        machine.write("var/lib/wangcoin/state/hours.jsonl", lines)
    assert "too little" in given["why"]
    (machine.money / "memory.json").unlink()
    assert machine.run(300)["profile"]


def test_damaged_and_missing_files_of_ours(machine):
    machine.normal()
    machine.run()
    for name in ("memory.json", "leftovers.json", "decision.json", "samples.jsonl"):
        (machine.money / name).write_text('{"')
    assert machine.run(300)["profile"]
    machine.write("var/lib/wangcoin/state/bench.json", "[")
    (machine.money / "memory.json").write_text("[]")
    assert machine.run(300)["profile"]


def test_lines_of_another_kind(machine):
    machine.normal()
    machine.run()
    for name in ("money/samples.jsonl", "state/hours.jsonl"):
        machine.write(f"var/lib/wangcoin/{name}", "{}\n[]\n1\n")
    assert machine.run(300)["profile"]


@pytest.mark.parametrize(
    "record",
    [{"address": None}, RECORD | {"address": " "}, {"checksum_ok": True}, []],
)
def test_a_record_without_an_address(machine, web, record):
    machine.write("etc/wangcoin/payout/pearl.json", json.dumps(record))
    assert machine.run()["profile"] is None
    assert "no payout record" in machine.json("decision.json")["why"]


def test_a_worker_named_like_the_address(machine, web):
    machine.normal()
    workers = {ADDRESS: Worker(1, 1, START), None: Worker(1, 1, START - 2 * DAY)}
    web.answers["account"] = replace(LISTED, workers=workers)
    assert len(machine.run()["alerts"]) == 1
    for file in machine.money.iterdir():
        assert ADDRESS not in file.read_text()


def test_status_read_after_slow_sites(machine, web, monkeypatch, doing):
    clock = [1000.0]
    monkeypatch.setattr(market.time, "monotonic", lambda: clock[0])

    def slow():
        clock[0] += 90
        return LISTED

    web.answers["account"] = slow
    cards = {str(n): {"doing": "used" if n == 0 else "off"} for n in range(4)}
    status = {"time": START + 90, "cards": cards}
    machine.write("var/lib/wangcoin/state/status.json", json.dumps(status))
    machine.run()
    assert doing[-1][0] == "used"


def test_no_question_begins_after_the_time_is_up(machine, web, monkeypatch):
    machine.normal()
    machine.run()
    web.names()
    clock = [1000.0]
    monkeypatch.setattr(market.time, "monotonic", lambda: clock[0])

    def slow():
        clock[0] += market.LIMIT_S
        return replace(POOL, last_block=machine.now)

    monkeypatch.setattr(sources, "luckypool", lambda _coin: slow())
    machine.run(300)
    assert not {"account", "own"} & set(web.names())


@pytest.mark.parametrize("last", range(6))
def test_a_run_that_is_killed_while_it_writes(machine, web, monkeypatch, last):
    """After so many files; the next run gets everything right."""
    write, left = market._write, [last]

    def dies(file, text):
        if file.name != "own-addresses":
            left[0] -= 1
            if left[0] < 0:
                raise KeyboardInterrupt
        write(file, text)

    paid = [Payment("aa11", START - 60, 6.0), Payment("bb22", START - 30, 5.5)]
    web.answers["account"] = replace(LISTED, payments=paid[:1])
    assert machine.run()["alerts"] == []
    web.answers["account"] = replace(LISTED, payments=paid)
    web.answers |= {"arrived": {"aa11": (6.0, "settled")}, "address": False}
    monkeypatch.setattr(market, "_write", dies)
    with pytest.raises(KeyboardInterrupt):
        run(machine.root, machine.now + HOUR)
    monkeypatch.setattr(market, "_write", write)
    web.answers |= {"address": Missing, "arrived": Missing}
    given = machine.run(HOUR + 300)
    if last >= 3:  # memory.json is one of them
        assert "no longer lists" in given["why"]
    assert any("more before the first" in alert["text"] for alert in given["alerts"])
    web.answers |= {"address": True, "arrived": {"aa11": (6.0, "settled")}}
    machine.run(300)
    assert [row["txid"] for row in machine.payouts()] == ["aa11"]
    assert next(iter(machine.json("first.json").values()))["state"] == "normal"


def test_a_rest_keeps_its_date_through_a_run_killed_between_its_files(
    machine, web, monkeypatch
):
    """The next run changes the pool once more and keeps the date."""
    for reader, name in [("kryptex", "pool"), ("kryptex_account", "account")]:
        monkeypatch.setattr(sources, reader, lambda *a, name=name: web.ask(name, *a))
    share = START - 2 * DAY
    workers = {"w0": Worker(0.0, 1e18, share)}
    web.answers["account"] = replace(LISTED, credited=4.0, workers=workers)
    profile = "opt/wangcoin/profiles/pearl-krig/profile.json"
    machine.write(profile, json.dumps(KX))  # without a rate: nothing is mined
    machine.run()
    dated = (share, share + 90 * DAY)
    left = machine.json("leftovers.json")["pearl"]
    assert (left["last_share"], left["expires"]) == dated
    machine.write(profile, json.dumps(KRIG))  # the same address at LuckyPool
    write = market._write

    def dies(file, text):
        if file.name == "memory.json":
            raise KeyboardInterrupt
        write(file, text)

    monkeypatch.setattr(market, "_write", dies)
    with pytest.raises(KeyboardInterrupt):
        machine.run(300)
    monkeypatch.setattr(market, "_write", write)
    former = first_key(KX, ADDRESS)
    assert list(machine.json("leftovers.json")) == [former]
    assert machine.json("memory.json")["accounts"]["pearl"][0] == former
    machine.run(300)
    left = machine.json("leftovers.json")[former]
    assert (left["last_share"], left["expires"]) == dated
    assert left["text"] == POOL_CHANGED.format("kryptex")


def test_the_benchmark_file(machine):
    machine.normal()
    block = {"profile": KRIG["name"], "cards": [3], "from": START, "to": START + DAY}
    machine.write("var/lib/wangcoin/state/bench.json", json.dumps([block]))
    assert machine.run()["cards"] == [3]


def test_systemd_can_start_it():
    file = Path(market.__file__)
    assert file.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert file.stat().st_mode & 0o111 == 0o111


def test_the_order_of_the_files(machine, web, monkeypatch):
    machine.normal()
    paid = [Payment("aa11", START - 60, 6.0)]
    web.answers["account"] = replace(LISTED, payments=paid)
    machine.run()
    web.answers["arrived"] = {"aa11": (6.0, "settled")}
    written = []
    write = market._write
    monkeypatch.setattr(
        market,
        "_write",
        lambda file, text: (written.append(file.name), write(file, text)),
    )
    machine.run(HOUR)
    assert written == [
        "own-addresses",
        "payouts.csv",
        "leftovers.json",
        "memory.json",
        "decision.json",
        "first.json",
        "samples.jsonl",
    ]


def test_no_word_about_the_address_in_the_log(machine, web, capfd):
    machine.run()
    web.answers["address"] = False
    machine.run(HOUR)
    assert ADDRESS not in "".join(capfd.readouterr())


# --- Kryptex, and one pool for each coin

KX = KRIG | {"name": "pearl-kx", "pool": "kryptex"}
LOW = "the payout threshold is 1, below 5"


class AtKryptex(World):
    """The pool has no counter of the hashes or the shares that it credits."""

    def account(self):
        account = super().account()
        if account is None:
            return None
        workers = {n: replace(w, hashes=0.0) for n, w in account.workers.items()}
        return replace(account, accepted=0, rejected=0, workers=workers)


def at_kryptex(*profiles, normal=True) -> World:
    """Pearl at Kryptex, where a new address has a payout threshold of 1 coin, and
    nothing comes in unless a test says so."""
    w = AtKryptex(*(profiles or (KX,)), normal=normal)
    pool = w.answers["pearl/pool"]
    w.answers["pearl/pool"] = replace(pool, fee=0.03, default_threshold=1.0)
    w.threshold, w.credited, w.earning = 1.0, 0.0, None
    return w


def test_at_kryptex_the_last_block_is_the_pools_own():
    """It does not say when the network found its last one."""
    late = facts(pool=(replace(POOL, last_block=START - 7201), 0))
    assert eligible(KRIG, late, START, True) == [
        "the network has found no block for 2 hours"
    ]
    reasons = eligible(KX, late, START, True, rated=False)
    assert reasons == ["the pool has found no block for 2 hours"]
    in_time = facts(pool=(replace(POOL, last_block=START - 7200), 0))
    assert eligible(KX, in_time, START, True, rated=False) == []


def test_a_new_address_at_kryptex_mines_with_the_default_threshold_of_1():
    w = at_kryptex(normal=False)
    w.known = False
    assert w.run()["profile"] == KX["name"]
    assert w.pass_hours(2)["profile"] == KX["name"]
    assert w.alerts == []


def test_at_kryptex_no_credited_work_is_judged():
    w = at_kryptex()
    w.threshold = 5.0
    w.run()
    for _ in range(36):
        assert w.pass_hours(1)["cards"] is None  # all of them
    assert w.decision["profile"] == KX["name"]
    assert market.work(KX, w.hours, w.memory["samples"]) == []
    assert w.memory["trials"] == {}
    assert w.alerts == []


@pytest.mark.parametrize("where", ["credited", "pending"])
def test_at_kryptex_a_threshold_of_1_is_tolerated_below_an_eighth_of_it(where):
    w = at_kryptex(normal=False)
    setattr(w, where, 0.12)
    assert w.run()["profile"] == KX["name"]
    setattr(w, where, 0.125)
    assert w.wait(300)["profile"] is None
    assert w.decision["why"] == LOW
    assert w.alerts == [f"nothing is mined: {LOW}"]
    w.threshold = 5.0  # raised on the pool's site
    assert w.wait(300)["profile"] == KX["name"]
    w.credited = 3.0
    assert w.pass_hours(2)["profile"] == KX["name"]
    assert len(w.alerts) == 1


def test_at_kryptex_what_is_credited_and_pending_counts_together():
    w = at_kryptex(normal=False)
    w.credited = w.pending = 0.06
    assert w.run()["profile"] == KX["name"]
    w.credited = w.pending = 0.6 / 8  # 60% of an eighth of the threshold, each
    assert w.wait(300)["profile"] is None
    assert w.decision["why"] == LOW


def test_at_kryptex_an_old_account_answer_tolerates_no_low_threshold():
    w = at_kryptex()
    w.pending = 0.1
    assert w.run()["profile"] == KX["name"]
    w.down = {"pearl/account"}
    assert w.wait(FRESH_S)["profile"] == KX["name"]
    assert w.wait(300)["profile"] is None
    assert w.decision["why"] == LOW


def test_at_kryptex_an_old_answer_about_a_new_address_tolerates_nothing():
    w = at_kryptex(normal=False)
    w.known = False
    assert w.run()["profile"] == KX["name"]
    w.down = {"pearl/account"}
    assert w.wait(FRESH_S)["profile"] == KX["name"]
    assert w.wait(300)["profile"] is None
    assert w.decision["why"].startswith(LOW)


def test_at_kryptex_an_old_pool_answer_alone_tolerates_a_new_address():
    w = at_kryptex(normal=False)
    w.known = False
    assert w.run()["profile"] == KX["name"]
    w.down = {"pearl/pool"}  # only the default threshold comes from it
    assert w.wait(FRESH_S + 300)["profile"] == KX["name"]
    assert w.now - w.read["pearl/pool"][1] > FRESH_S
    assert w.read["pearl/account"] == (None, w.now)
    assert w.alerts == []


@pytest.mark.parametrize("known", [True, False])
def test_at_luckypool_a_low_threshold_stops_however_little_is_there(known):
    w = World(normal=known)
    w.known, w.threshold, w.credited = known, 1.0, 0.0
    w.answers["pearl/pool"] = replace(w.answers["pearl/pool"], default_threshold=1.0)
    assert w.run()["profile"] is None
    assert w.decision["why"] == LOW


def pool_questions(profiles, records=None) -> list[tuple]:
    records = {"pearl": RECORD} if records is None else records
    asked = market.questions(profiles, records, blank(), FakeKraken(None))
    return [(q.source, q.every, q.ask, q.args) for q in asked if q.site == "pool"]


def other_questions(profiles) -> list[tuple]:
    asked = market.questions(profiles, {"pearl": RECORD}, blank(), FakeKraken(None))
    return [(q.site, q.source, q.every, q.args) for q in asked if q.site != "pool"]


def test_at_luckypool_the_questions_are_what_they_were():
    assert pool_questions([KRIG]) == [
        ("pearl/pool", 0, sources.luckypool, ("pearl",)),
        ("pearl/account", 0, sources.luckypool_account, ("pearl", ADDRESS)),
        ("own", 0, sources.own_address, ("pearl",)),
    ]


def test_kryptex_is_asked_about_the_coin_by_its_ticker():
    assert pool_questions([KX]) == [
        ("pearl/pool", 0, sources.kryptex, ("prl",)),
        ("pearl/account", 0, sources.kryptex_account, ("prl", ADDRESS)),
        ("own", 0, sources.own_address, ("pearl", "kryptex")),
    ]
    assert other_questions([KX]) == other_questions([KRIG]) != []


def test_kryptex_is_asked_about_no_account_without_an_address():
    assert pool_questions([KX], {}) == [
        ("pearl/pool", 0, sources.kryptex, ("prl",)),
        ("own", 0, sources.own_address, ("pearl", "kryptex")),
    ]


def test_an_empty_pool_name_is_no_pool_name():
    """As for the installer: profiles that name no pool do not name two."""
    none = [
        {"coin": "pearl"},
        {"coin": "pearl", "pool": ""},
        {"coin": "pearl", "pool": None},
    ]
    assert market.mixed(none) == set()
    assert market.mixed([*none, KX]) == {"pearl"}
    assert market.mixed([KRIG, KX, OPAL]) == {"pearl"}


@pytest.mark.parametrize(
    ("profiles", "args"),
    [([KX, OPAL], ("pearl", "kryptex")), ([OPAL, KX], ("opal",))],
)
def test_two_coins_at_two_pools_have_one_own_question_of_the_first(profiles, args):
    asked = market.questions(profiles, {"pearl": RECORD}, blank(), None)
    own = [(q.site, q.every, q.ask, q.args) for q in asked if q.source == "own"]
    assert own == [("pool", 0, sources.own_address, args)]


def test_a_coin_that_kryptex_does_not_have():
    opal = OPAL | {"pool": "kryptex"}
    w = World(opal)
    w.known = False  # nobody asks the pool about the account
    assert w.run()["profile"] is None
    assert w.decision["why"] == "this job cannot read the pool of opal-x"
    assert len(w.alerts) == 1
    asked = market.questions([opal], {"opal": RECORD}, blank(), None)
    assert [q.source for q in asked if q.site == "pool"] == []


TWO_POOLS = (
    "the profiles of pearl name more than one pool; nothing of the coin is asked or "
    "mined until they name one"
)


def test_a_coin_whose_profiles_name_two_pools_is_neither_asked_nor_mined():
    memory = blank()
    memory["sent"]["pearl"] = {"aa11": [NOON, 6.0, first_key(KRIG, ADDRESS), 0.0]}
    assert market.awaited(memory, "pearl")
    profiles, records = [KRIG, KX, OPAL], {"pearl": RECORD}
    asked = market.questions(profiles, records, memory, FakeKraken(None))
    assert [q.source for q in asked if q.source.startswith("pearl")] == []
    assert {q.source.partition("/")[0] for q in asked} == {"rankings", "own", "opal"}
    own = [(q.site, q.every, q.ask, q.args) for q in asked if q.source == "own"]
    assert own == [("pool", 0, sources.own_address, ("opal",))]
    w = World(KRIG, KX)
    day = w.now
    w.bench = [
        {"profile": KRIG["name"], "cards": [2], "from": day, "to": day + DAY},
        {"profile": KX["name"], "cards": [2], "from": day + DAY, "to": day + 2 * DAY},
    ]
    assert w.run()["profile"] is None
    assert w.decision["why"] == "the profiles of pearl name more than one pool"
    # by then the rankings would call pearl a newcomer
    assert {w.wait(HOUR)["profile"] for _ in range(4 * 24)} == {None}
    assert w.alerts == [TWO_POOLS]


def test_of_a_coin_whose_profiles_name_two_pools_no_rest_is_told():
    w = leave()
    assert "set the payout threshold to 3.99" in one_day_later(w)["text"]
    told = len(w.alerts)
    w.profiles.append(KX)
    w.wait(300)
    assert w.alerts[told:] == [TWO_POOLS]


@pytest.mark.parametrize("of", ["the coin", "a former address"])
def test_no_alert_tells_a_rest_of_a_coin_whose_profiles_name_two_pools(of):
    if of == "the coin":
        w = leave(balance=2.0)
        w.now = one_day_later(w)["last_share"] + 30 * DAY
        key = "leftover pearl"
    else:
        w = World()
        w.credited, w.pending, w.earning = 3.0, 1.0, None
        w.run()
        w.answers["pearl/record"] = RECORD | {"address": "prl1testaddressb"}
        key = f"leftover {first_key(KRIG, ADDRESS)}"
    w.wait(300)

    def rests(keys):
        return [name for name in keys if name.startswith("leftover")]

    assert rests(alert["key"] for alert in w.decision["alerts"]) == [key]
    w.profiles.append(KX)
    w.wait(300)
    assert rests(alert["key"] for alert in w.decision["alerts"]) == []
    assert rests(w.memory["told"]) == []


def test_a_rest_of_a_coin_whose_profiles_name_two_pools_keeps_no_offer():
    w = leave()
    assert "set the payout threshold to 3.99" in one_day_later(w)["text"]
    w.profiles.append(KX)
    w.wait(300)
    left = w.memory["leftovers"]["pearl"]
    assert left["flush"] is None
    assert "set the payout threshold" not in left["text"]
    assert left["balance"] == 4.0
    assert left["text"] == "pearl: 4 coins are left at the pool"


def test_a_second_pool_changes_nothing_that_is_known_of_the_coin():
    w = World(KRIG, OPAL)
    w.answers |= {"opal/bid": 1.0, "opal/second": 1.0}
    w.credited, w.earning = 4.0, None
    w.payments = [Payment("aa11", w.now, 6.0)]
    assert w.run()["profile"] == KRIG["name"]
    account = list(w.memory["accounts"]["pearl"])
    w.profiles.append(KX)
    w.rates[KX["name"]] = {"hs": HS}
    assert w.pass_hours(2)["profile"] == OPAL["name"]
    assert w.alerts == [TWO_POOLS]  # and none that the payout is not looked for
    w.profiles.remove(KX)
    w.answers["pearl/arrived"] = {"aa11": (6.0, "settled")}
    w.wait(300)
    assert w.memory["accounts"]["pearl"] == account
    assert w.memory["leftovers"] == {}
    assert [row["txid"] for row in w.memory["payouts"]] == ["aa11"]
    assert len(w.alerts) == 1


ADDRESS_CHANGED = (
    "pearl: 4 coins were left at the pool when the address was changed; the pool pays "
    "them to the former address, if at all"
)
POOL_CHANGED = (
    "pearl: 4 coins were left at {} when the pool was changed; it pays them once its "
    "payout threshold is reached, if at all"
)


@pytest.mark.parametrize(
    ("before", "pool", "address", "text"),
    [
        (KRIG, "kryptex", ADDRESS, POOL_CHANGED.format("luckypool")),
        (KX, "luckypool", ADDRESS, POOL_CHANGED.format("kryptex")),
        (KRIG, "luckypool", "prl1testaddressb", ADDRESS_CHANGED),
        (KRIG, "kryptex", "prl1testaddressb", ADDRESS_CHANGED),
    ],
)
def test_what_is_left_when_the_pool_or_the_address_changes(before, pool, address, text):
    w = World(before)
    w.credited, w.pending, w.earning = 3.0, 1.0, None
    w.run()
    w.profiles = [before | {"pool": pool}]
    w.answers["pearl/record"] = w.answers["pearl/record"] | {"address": address}
    w.wait(300)
    ((name, left),) = w.memory["leftovers"].items()
    assert name == first_key(before, ADDRESS)
    assert left["text"] == text
    assert (left["last_share"], left["expires"]) == (w.now, None)
    assert w.alerts == [text]


@pytest.mark.parametrize("before", [KX, KRIG])
def test_a_rest_keeps_a_known_date_when_the_pool_changes(before):
    w = leave(balance=2.0, pearl=before)
    share = w.now
    assert one_day_later(w)["last_share"] == share
    w.profiles = [OPAL, KRIG if before is KX else KX]
    w.wait(300)
    left = w.memory["leftovers"][first_key(before, ADDRESS)]
    dated = (share, share + 90 * DAY) if before is KX else (w.now, None)
    assert (left["last_share"], left["expires"]) == dated


def test_a_change_of_pool_made_twice_keeps_the_date_of_the_former_one():
    """A run that died before memory.json makes it again, when the rest at the new
    pool is listed under the coin's name already."""
    w = leave(balance=2.0, pearl=KX)
    share = w.now
    one_day_later(w)
    accounts = json.loads(json.dumps(w.memory["accounts"]))
    w.profiles = [OPAL, KRIG]
    w.wait(300)
    former = first_key(KX, ADDRESS)
    assert w.memory["leftovers"].keys() == {former, "pearl"}
    assert w.memory["leftovers"]["pearl"]["expires"] is None
    w.memory["accounts"] = accounts  # as memory.json had them
    w.wait(300)
    left = w.memory["leftovers"][former]
    assert (left["last_share"], left["expires"]) == (share, share + 90 * DAY)


def test_a_rest_at_a_pool_that_is_the_coins_again_is_no_former_one():
    """So its date cannot count the next time the coin leaves that pool."""

    def former(w) -> set[str]:
        return {name for name in w.memory["leftovers"] if "/" in name}

    w = leave(balance=2.0, pearl=KX)
    one_day_later(w)
    at_kryptex, at_luckypool = first_key(KX, ADDRESS), first_key(KRIG, ADDRESS)
    w.profiles = [OPAL, KRIG]
    w.wait(300)
    assert former(w) == {at_kryptex}
    w.profiles = [OPAL, KX]
    w.wait(300)
    assert former(w) == {at_luckypool}
    w.profiles = [OPAL, KRIG]
    w.wait(300)
    assert former(w) == {at_kryptex}


def test_kryptex_keeps_a_rest_for_90_days_after_its_last_share():
    w = leave(balance=2.0, pearl=KX)
    share = w.now
    left = one_day_later(w)
    assert (left["last_share"], left["expires"]) == (share, share + 90 * DAY)
    change(w, workers={})  # it lists the workers of the last 24 hours only
    w.pass_hours(2)
    assert w.memory["leftovers"]["pearl"]["expires"] == share + 90 * DAY
    assert not [text for text in w.alerts if "left" in text]
    w.now = share + 76 * DAY + 1
    w.run()
    assert w.alerts[-1] == (
        "pearl: coins are left at the pool without a share for a long time; it keeps "
        "them for 90 days"
    )


UNKNOWN_SHARE = (
    "pearl: coins are left at the pool, and when it had its last share is not known; "
    "it keeps them for 90 days"
)


@pytest.mark.parametrize("pearl", [KX, KRIG])
def test_a_rest_first_seen_without_a_worker(pearl):
    w = leave(balance=2.0, pearl=pearl)
    change(w, workers={})
    w.wait(300)
    left = w.memory["leftovers"]["pearl"]
    assert (left["last_share"], left["expires"]) == (w.now, None)
    alerts = [UNKNOWN_SHARE] if pearl is KX else []  # at once at Kryptex
    assert w.alerts == alerts
    w.wait(300)
    assert w.memory["leftovers"]["pearl"]["expires"] is None
    assert ("leftover pearl" in w.memory["told"]) is (pearl is KX)
    assert w.alerts == alerts


def test_kryptex_dates_a_rest_once_it_lists_a_share():
    w = leave(balance=2.0, pearl=KX)
    change(w, workers={})
    w.pass_hours(1)
    share = w.now + 60  # a share after the rest was first seen
    change(w, workers={"w0": Worker(0.0, 1e18, share)})
    w.wait(300)
    assert w.memory["leftovers"]["pearl"]["expires"] == share + 90 * DAY
    assert "leftover pearl" not in w.memory["told"]
    assert w.alerts == [UNKNOWN_SHARE]


NO_SHARE = {"w0": Worker(0.0, 1e18, 0.0)}  # a worker listed without its last share


def test_kryptex_counts_no_worker_without_a_share():
    w = leave(balance=2.0, pearl=KX)
    change(w, workers=NO_SHARE)
    w.wait(300)
    left = w.memory["leftovers"]["pearl"]
    assert (left["last_share"], left["expires"]) == (w.now, None)
    assert w.alerts == [UNKNOWN_SHARE]
    w.wait(300)
    assert w.memory["leftovers"]["pearl"]["expires"] is None
    assert "leftover pearl" in w.memory["told"]
    assert w.alerts == [UNKNOWN_SHARE]


def test_at_luckypool_a_worker_without_a_share_keeps_a_rest_unlisted():
    w = leave(balance=2.0)
    change(w, workers=NO_SHARE)
    one_day_later(w)
    w.now += 31 * DAY
    w.run()
    assert w.memory["leftovers"] == {}  # as it was: such a worker counts as a share now
    assert not [text for text in w.alerts if "left" in text]


@pytest.mark.parametrize("pearl", [KX, KRIG])
def test_a_share_from_before_a_rest_was_first_seen(pearl):
    w = leave(balance=2.0, pearl=pearl)
    change(w, workers={})
    w.pass_hours(1)
    seen, share = w.now, w.now - HOUR
    change(w, workers={"w0": Worker(0.0, 1e18, share)})
    w.wait(300)
    left = w.memory["leftovers"]["pearl"]
    # At LuckyPool as it was: the time when the rest was first seen stays.
    dated = (share, share + 90 * DAY) if pearl is KX else (seen, None)
    assert (left["last_share"], left["expires"]) == dated
    assert w.alerts == ([UNKNOWN_SHARE] if pearl is KX else [])
