#!/usr/bin/python3 -I
"""Decides every 5 minutes which profile may mine, and watches that payouts arrive.

One run asks pools, exchanges and rankings, writes one decision, which holds for three
hours, and ends. It is the only program that gets the exchange key. What does not answer
counts with its last good answer and the age of that. If this program fails, its last
decision runs out and nothing is mined.
"""

import contextlib
import csv
import hashlib
import io
import json
import math
import re
import statistics
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wangcoin import sources  # noqa: E402
from wangcoin.kraken import Kraken  # noqa: E402
from wangcoin.payout import (  # noqa: E402
    ARRIVED,
    DUST,
    FRESH_S,
    First,
    checks,
    first_payout,
    flush_ok,
    unconfirmed,
    warnings,
)
from wangcoin.sources import Account, Missing, Payment, Pool, Worker  # noqa: E402

HOUR, DAY = 3600, 86400
LIMIT_S = 170  # for all questions of a run
VALID_S = 3 * HOUR  # a decision
NEW_S = 600
STATUS_S = 3 * HOUR  # what the exchange says about its market
CHAIN_S = HOUR
DEPOSITS_S = 6 * HOUR  # so long they may be closed
SECOND = 0.1  # how far apart the two prices may be
NEAR = 0.02  # bids this close to the best one count
SWITCH = 1.15  # how much better another coin must be
WORK = 0.5  # the least share of the benchmarked work
LITTLE = (
    0.85  # less of it over a day of mining is worth a look; chance makes 3% of a day
)
WINDOW_S = 6 * HOUR  # of mining
TRIAL_S = 3000  # of mining: an hour, less the minutes until its first run
MARK_S = 420  # a run every 5 minutes comes so soon after a whole hour
WAITS_H = (1, 2, 4, 8, 12)  # before a trial, by the number of failed ones
STARVED_H = 6  # so many starved hours in a row do not count
# A balance without new shares; None: not known.
POOL_KEEPS_DAYS = {"luckypool": None, "kryptex": 90}
FORKING = {"pearl"}  # coins with a fork ahead that somebody can be asked about
OF_ACCOUNT = {"credited", "pending", "accepted", "rejected", "hashes"}  # in samples
NEVER = (None, math.inf)
GOOD = {"state": "good", "tries": 0, "at": 0.0}
MISSING = re.compile("not read|not say|no answer|no valid")
NOBODY = {"profile": None, "since": 0.0, "bench": False}
COLUMNS = ("time", "coin", "amount", "txid", "usd_bid", "bid_time")


class Known(str):
    """A reason that needs no alert: it is part of the plan or has an alert of its own."""


def _age(now: float, at: float) -> float:
    """Endless for a time to come: since then the clock was set back."""
    return now - at if at <= now else math.inf


def score(hs: float, pool: Pool, bid: float, sell_fee: float) -> float:
    """What a card with `hs` credited hashes per second earns a day, after fees."""
    coins = hs / pool.net_hs * DAY / pool.block_time * pool.reward
    return coins * bid * (1 - pool.fee) * (1 - sell_fee)


def pick(
    current: str | None, scores_24h: dict[str, float], since: float, now: float
) -> str | None:
    """The profile to run. `scores_24h` has the eligible ones; `current` runs `since`."""
    best = max(scores_24h, key=scores_24h.get, default=None)
    if current not in scores_24h:
        return best
    better = scores_24h[best] >= SWITCH * scores_24h[current]
    return best if better and abs(now - since) >= DAY else current


def mixed(profiles: list[dict]) -> set[str]:
    """The coins whose profiles name more than one pool: this job knows a coin at one."""
    pools = {}
    for profile in profiles:
        pools.setdefault(profile["coin"], set()).add(profile.get("pool") or None)
    return {coin for coin, names in pools.items() if len(names) > 1}


def payout_reasons(profile: dict, facts: dict) -> list[str]:
    """Why a payout might be lost."""

    def fact(source: str):
        return facts.get(f"{profile['coin']}/{source}", NEVER)

    pool_name = profile["pool"]
    unknown = pool_name == "kryptex" and profile["coin"] not in sources.KRYPTEX_TICKERS
    if pool_name not in POOL_KEEPS_DAYS or unknown:
        return [f"this job cannot read the pool of {profile['name']}"]
    record, first = fact("record")[0], fact("first")[0]
    if not record:
        return [f"there is no payout record for {profile['coin']}"]
    if not facts["key"][0]:
        return ["there is no usable key for reading Kraken's deposits"]
    (account, age), (pool, pool_age) = fact("account"), fact("pool")
    # A threshold that is too low may wait while the balance is small only at a pool
    # that lets it be raised after a share alone, and while the pool's answer is fresh.
    tolerant = age <= FRESH_S and pool_name == "kryptex"
    threshold = account and account.threshold
    balance = account.credited + account.pending if account and tolerant else None
    if not account and pool and not first.seen:  # a new address
        threshold, age = pool.default_threshold, max(age, pool_age)
        balance = 0.0 if tolerant else None
    address, address_age = fact("address")
    reasons = checks(
        record,
        profile["exchange"]["network"],
        threshold,
        fact("minimum")[0],
        address if address_age < DAY else None,
        age,
        fact("minimum")[1],
        pool and pool.payout_fee,
        not account or account.payouts_on,
        balance=balance,
    )
    normal = fact("normal")[0]  # known after a balance was left at the pool
    if normal and threshold is not None and threshold < normal:
        reasons.append(f"the payout threshold has to be back to {normal:g}")
    elif normal and age > NEW_S:
        reasons.append(Known("no recent answer: whether the threshold is back"))
    if first.state == "waiting":
        reasons.append(Known("the pool has yet to make the first payout"))
    elif first.state == "confirming":
        reasons.append(Known("the first payout has yet to arrive at the exchange"))
    elif first.blind:
        why = "the pool is silent, and the first payout may be near"
        reasons.append(Known(why))
    if fact("unconfirmed")[0]:
        reasons.append(Known("a payout has not arrived at the exchange in a day"))
    return reasons


def eligible(
    profile: dict, facts: dict, now: float, running: bool, rated: bool = True
) -> list[str]:
    """Reasons not to mine. A running profile may live on old answers for a day; a
    benchmark needs no rate."""

    def fact(source: str):
        return facts.get(f"{profile['coin']}/{source}", NEVER)

    def old(age: float, fresh: float, what: str) -> bool:
        limit = DAY if running else fresh
        if age > limit:
            text = f"no answer: {what}"
            reasons.append(text if age > DAY else Known(text))
        return age > limit

    if profile["coin"] in mixed(facts["profiles"][0]):  # it has an alert of its own
        return [Known(f"the profiles of {profile['coin']} name more than one pool")]
    reasons = payout_reasons(profile, facts)
    (price, price_age), (pool, pool_age) = fact("price"), fact("pool")
    (sells, sells_age), (depth, depth_age) = fact("sells"), fact("depth")
    rate = facts["rates"][0].get(profile["name"])
    if rated and not rate:
        reasons.append(f"{profile['name']} has no benchmarked rate")
    if sells is False:
        reasons.append("the exchange does not offer it for sale now")
    else:
        old(sells_age, STATUS_S, "whether the exchange sells it")
    closed, closed_s = fact("suspended")
    if closed and closed_s > DEPOSITS_S:
        reasons.append("the exchange has had its deposits closed for 6 hours")
    old(fact("deposits")[1], STATUS_S, "whether the exchange takes deposits")
    old(depth_age, STATUS_S, "how much the exchange's buyers would take")
    old(price_age, NEW_S, "a price on which two exchanges agree")
    if not old(pool_age, CHAIN_S, "how the chain is doing"):
        usual = fact("block_time")[0] or pool.block_time
        if now - pool_age - pool.last_block > 2 * HOUR:
            # Kryptex tells of its own blocks only, not of the network's last one.
            who = "the pool" if profile["pool"] == "kryptex" else "the network"
            reasons.append(f"{who} has found no block for 2 hours")
        if pool.block_time > 2 * usual:
            reasons.append("the network's blocks take more than twice as long as usual")
        fork = fact("fork")[0]
        if fork and pool.height >= fork and not profile["runs_after_fork"]:
            reasons.append(f"{profile['name']} cannot mine after the fork")
    if pool and price and depth is not None:
        hs = rate["hs"] if rate else 0
        week = 7 * len(facts["cards"][0]) * score(hs, pool, price, 0)
        if week >= depth:
            reasons.append("a week's production would push the price down")
    return reasons


# --- credited work


@dataclass(frozen=True)
class Work:
    """What the pool credited to one card for one whole hour."""

    start: float  # of the first of the two samples it is measured with
    card: int
    mined: float  # seconds
    hashes: float


def _counted(hours: list[dict]) -> tuple[set[int], int]:
    """The mining hours that count, and how many starved ones the last row has."""
    starved = {  # the same for all cards: they share one slice
        line["hour"]: line["starved"]
        for line in sorted(hours, key=lambda line: line["hour"])
        if line["mining_s"]
    }
    counted, row = set(), 0
    for hour, short_of_cpu in starved.items():
        row = row + 1 if short_of_cpu else 0
        if not 0 < row <= STARVED_H:
            counted.add(hour)
    return counted, row


def present_cards(hours: list[dict], status: dict) -> dict[int, str | None]:
    """The number of each card -> its UUID, from the last hours and the status.json of the
    controller. After a restart of the host the driver may number them in another order;
    the pool knows them by number only."""
    known = {line["minor"]: line.get("uuid") for line in hours}
    now = {int(n): card.get("uuid") for n, card in status.get("cards", {}).items()}
    return known | {number: uuid for number, uuid in now.items() if uuid}


def of_present_cards(hours: list[dict], uuids: dict[int, str | None]) -> list[dict]:
    """Without the hours in which a number was another card's, or that are there twice
    because the clock was set back."""
    lines = Counter((line["hour"], line["minor"]) for line in hours)
    return [
        line
        for line in hours
        if line.get("uuid") == uuids[line["minor"]]
        and lines[line["hour"], line["minor"]] == 1
    ]


def work(profile: dict, hours: list[dict], samples: list[dict]) -> list[Work]:
    """The hours that count and in which nothing but this profile ran, newest first."""
    if profile.get("pool") == "kryptex":  # it has no counter of credited work
        return []
    marks = {}  # the first sample of each hour of the clock
    for sample in samples:
        if sample["time"] % HOUR <= MARK_S:
            marks.setdefault(sample["time"] // HOUR, sample)
    counted, _ = _counted(hours)
    # An hour has two lines for a card if the clock was set back. The samples do not say
    # what the pool counted in which of the two, so neither counts.
    lines = Counter((line["hour"], line["minor"]) for line in hours)
    found = []
    for line in sorted(hours, key=lambda line: line["hour"], reverse=True):
        number = line["hour"] // HOUR
        if line["hour"] not in counted or not {number, number + 1} <= marks.keys():
            continue
        if not line["mining_s"] or lines[line["hour"], line["minor"]] > 1:
            continue
        if line.get("mixed"):
            continue
        before, after = marks[number], marks[number + 1]
        ran = after["ran"]
        if ran["profile"] != profile["name"] or ran["bench"]:
            continue
        if ran["since"] > before["time"]:
            continue
        then, later = (
            sample["coins"].get(profile["coin"], {}).get("hashes")
            for sample in (before, after)
        )
        if then is None or later is None:
            continue
        worker = f"w{line['minor']}"
        hashes = later.get(worker, 0) - then.get(worker, 0)
        if hashes >= 0:  # otherwise the pool has begun to count from zero
            found.append(Work(before["time"], line["minor"], line["mining_s"], hashes))
    return found


def judge(
    rows: list[Work], hs: float, least_s: float, window=WINDOW_S, share=WORK
) -> bool | None:
    """Whether the last six mining hours brought enough; None: they are too few."""
    mined = hashes = 0
    for row in rows:
        mined += row.mined
        hashes += row.hashes
        if mined >= window:
            break
    return hashes >= share * hs * mined if mined >= least_s else None


# --- the decision


def blank() -> dict:
    """What the job remembers, before its first run."""
    return {
        "first": {},  # first.json: first_key() -> First
        "leftovers": {},  # leftovers.json: coin -> what is left at its pool
        "samples": [],  # samples.jsonl
        "payouts": [],  # payouts.csv: those that have arrived
        # and in memory.json:
        "answers": {},  # source -> its last good answer
        "running": dict(NOBODY),
        "uuids": {},  # number of a card -> its UUID
        "decided": 0.0,  # when
        "mined": None,  # the last coin that was
        "accounts": {},  # coin -> first_key() of its address, since when, last balance
        "sent": {},  # coin -> the pool's payouts: id -> time, amount, first_key(), fees
        "trials": {},  # profile, or "profile card" -> GOOD, "paused" or "trial"
        "card": 0,  # the one that mines while only one may
        "mining": {},  # card -> since when, without a restart
        "restart": {},  # card -> number, as in decision.json
        "price": {},  # coin -> the last price two exchanges agreed on, and when
        "suspended": {},  # coin -> since when its deposits are closed
        "unread": {},  # source that has never answered -> since when
        "ranked": 0,  # when the rankings were last looked at
        "newcomers": {},  # coin -> on how many days in a row it was better
        "told": [],  # what is wrong and has had its alert
        "alerts": [],  # the last ones, for decision.json
    }


def first_key(profile: dict, address: str) -> str:
    """Names a first payout without the address: everybody may read first.json."""
    digest = hashlib.sha256(address.encode()).hexdigest()
    return f"{profile['coin']}/{profile['pool']}/{digest[:16]}"


def awaited(memory: dict, coin: str) -> dict[str, list]:
    """The pool's payouts that have not arrived: id -> time, amount, first_key(), fees."""
    booked = {row["txid"] for row in memory["payouts"] if row["coin"] == coin}
    sent = memory["sent"].get(coin, {})
    return {txid: payout for txid, payout in sent.items() if txid not in booked}


def decide(facts: dict, memory: dict, now: float) -> dict:
    """The content of decision.json. Brings `memory` up to date, too.

    `facts`: source -> (value or None, its age in seconds).
    """
    return Market(facts, memory, now).decide()


class Market:
    def __init__(self, facts: dict, memory: dict, now: float):
        self.facts, self.memory, self.now = dict(facts), memory, now
        self.profiles = {p["name"]: p for p in facts["profiles"][0]}
        # Nothing of a coin whose profiles name two pools is asked or mined.
        self.mixed = mixed(facts["profiles"][0])
        self.coins = {
            p["coin"]: p for p in self.profiles.values() if p["coin"] not in self.mixed
        }
        self.cards = facts["cards"][0]
        self.wrong: dict[str, str] = {}  # what is wrong now: topic -> text
        memory["trials"] = self.trials = {
            name: entry
            for name, entry in memory["trials"].items()
            if name.partition(" ")[0] in self.profiles
        }
        uuids = {str(n): uuid for n, uuid in facts["uuids"][0].items()}
        for card in uuids:
            if uuids[card] != memory["uuids"].get(card):  # that was about another card
                for name in [name for name in self.trials if name.endswith(f" {card}")]:
                    del self.trials[name]
                memory["mining"].pop(card, None)
        memory["uuids"] |= uuids
        for entry in self.trials.values():
            entry["at"] = min(now, entry["at"])  # the clock may have been set back
        if _age(now, memory["decided"]) > VALID_S:  # nothing has run lately
            memory["running"] = dict(NOBODY)
        self.often = False  # whether this run takes a sample in any case

    def fact(self, coin: str, source: str):
        return self.facts.get(f"{coin}/{source}", NEVER)

    def new(self, coin: str, source: str, limit_s: float = NEW_S):
        """The answer if it is no older than that, else None."""
        value, age = self.fact(coin, source)
        return value if age <= limit_s else None

    def seen(self, coin: str, span: float, name: str) -> list:
        """What the samples of the last `span` seconds have under that name, the last
        one of every hour."""
        since = self.since(coin) if name in OF_ACCOUNT else 0
        hours = {
            sample["time"] // HOUR: sample["coins"][coin][name]
            for sample in self.memory["samples"]
            if name in sample["coins"].get(coin, {})
            and _age(self.now, sample["time"]) <= span
            and sample["time"] >= since
        }
        return list(hours.values())

    def since(self, coin: str) -> float:
        """Since when the coin has had its address."""
        return min(self.now, self.memory["accounts"].get(coin, ("", 0.0, 0.0))[1])

    def silent(self, coin: str, source: str) -> float:
        """How old the last answer is; if there never was one, how long it is awaited."""
        age, unread = self.fact(coin, source)[1], self.memory["unread"]
        name = f"{coin}/{source}"
        if age < math.inf:
            unread.pop(name, None)
            return age
        unread[name] = min(self.now, unread.get(name, self.now))
        return self.now - unread[name]

    def decide(self) -> dict:
        for coin in self.coins:
            self.look_at_coin(coin)
        for coin in self.mixed:
            self.wrong[f"pools {coin}"] = (
                f"the profiles of {coin} name more than one pool; nothing of the coin "
                "is asked or mined until they name one"
            )
        for coin in self.memory["sent"].keys() - self.coins.keys() - self.mixed:
            if awaited(self.memory, coin):
                self.wrong[f"uninstalled {coin}"] = (
                    f"{coin}: a payout has not arrived yet, and nobody looks for it "
                    "while no profile of the coin is installed"
                )
        self.take_sample()
        ran = self.memory["running"]
        plan = self.facts["bench"][0]
        bench = [b for b in plan if b["from"] <= self.now < b["to"]]
        if ran["profile"] in self.profiles:
            self.follow_work(self.profiles[ran["profile"]])
        profile, cards, why = self.benchmark(bench[-1]) if bench else self.choose()
        if (profile, bool(bench)) != (ran["profile"], ran["bench"]):
            ran = {"profile": profile, "since": self.now, "bench": bool(bench)}
            self.memory["running"], self.memory["mining"] = ran, {}
        self.memory["decided"] = self.now
        coin = profile and self.profiles[profile]["coin"]
        if coin:
            self.memory["mined"] = coin
            self.watch_shares(coin)
        self.watch_pools()
        self.watch_rankings(coin)
        self.look_at_leftovers(coin)
        self.report()
        return {
            "profile": profile,
            "cards": cards,
            "until": self.now + VALID_S,
            "why": why,
            "restart": self.memory["restart"],
            "alerts": [
                {"key": alert["key"], "text": alert["text"]}
                for alert in self.memory["alerts"]
            ],
        }

    # What the answers mean

    def look_at_coin(self, coin: str) -> None:
        """Adds to the facts what follows from several of them."""
        memory, now = self.memory, self.now
        record = self.fact(coin, "record")[0] or {}
        if record:
            key = first_key(self.coins[coin], record["address"])
            if memory["accounts"].setdefault(coin, [key, 0.0, 0.0])[0] != key:
                self.change_address(coin, key)

        def keep(source: str, value, at: float) -> None:
            self.facts[f"{coin}/{source}"] = (value, _age(now, at))

        bid, second = self.new(coin, "bid"), self.new(coin, "second")
        if bid and second and abs(bid / second - 1) <= SECOND + 1e-9:
            memory["price"][coin] = [bid, now - self.fact(coin, "bid")[1]]
        if coin in memory["price"]:
            keep("price", *memory["price"][coin])

        open_, age = self.fact(coin, "deposits")
        if open_:
            memory["suspended"].pop(coin, None)
        elif open_ is False:
            since = min(now, memory["suspended"].get(coin, now - age))
            memory["suspended"][coin] = since
            keep("suspended", True, since)

        if week := self.seen(coin, 7 * DAY, "block_time"):
            keep("block_time", statistics.median(week), now)
        if coin in memory["leftovers"]:
            keep("normal", memory["leftovers"][coin]["normal"], now)

        if coin in memory["accounts"]:
            self.follow_payouts(coin, record)

    def change_address(self, coin: str, key: str) -> None:
        """What was seen of the former one does not count for the new one."""
        memory = self.memory
        former, _, balance = memory["accounts"][coin]
        if balance > DUST:
            text = (
                f"{coin}: {balance:g} coins were left at the pool when the address was "
                "changed; the pool pays them to the former address, if at all"
            )
            _, pool, digest = former.split("/")
            if digest == key.split("/")[2]:  # the same address at another pool
                text = (
                    f"{coin}: {balance:g} coins were left at {pool} when the pool was "
                    "changed; it pays them once its payout threshold is reached, if "
                    "at all"
                )
            # A run that died before memory.json has moved the entry already, and
            # may have listed what is at the new pool under the coin's name.
            old = memory["leftovers"].get(former) or memory["leftovers"].get(coin, {})
            dated = old.get("expires") is not None  # a date that is known stays
            memory["leftovers"][former] = {
                "balance": balance,
                "last_share": old["last_share"] if dated else self.now,
                "expires": old["expires"] if dated else None,
                "normal": None,
                "flush": None,
                "offered": 0,
                "text": text,
            }
        memory["accounts"][coin] = [key, self.now, 0.0]
        memory["leftovers"].pop(coin, None)
        memory["leftovers"].pop(key, None)  # it is the coin's own again
        ours = {name for name, p in self.profiles.items() if p["coin"] == coin}
        if memory["running"]["profile"] in ours:
            memory["running"] = dict(NOBODY)
        for name in [n for n in self.trials if n.partition(" ")[0] in ours]:
            del self.trials[name]

    def booked(self, coin: str) -> dict[str, tuple[float, str]]:
        """The payouts that have arrived, as Kraken.arrived() has them, but without the
        amount: it was looked at before."""
        rows = [row for row in self.memory["payouts"] if row["coin"] == coin]
        return {row["txid"]: (0.0, ARRIVED[0]) for row in rows}

    def follow_payouts(self, coin: str, record: dict) -> None:
        """Books what has arrived, and keeps in mind what has not."""
        memory, now, key = self.memory, self.now, self.memory["accounts"][coin][0]
        account, age = self.fact(coin, "account")
        if account:
            memory["accounts"][coin][2] = account.credited + account.pending
        pool, fees = self.fact(coin, "pool")[0], record.get("deposit_page_fee", 0)
        if type(fees) not in (int, float) or not 0 <= fees < math.inf:
            fees = 0
        known = pool is not None and pool.payout_fee is not None
        fees = fees + pool.payout_fee if known else None
        # The pool shows only its newest payouts to the present address.
        sent = memory["sent"].setdefault(coin, {})
        for payment in account.payments if account else ():
            sent.setdefault(payment.txid, [payment.ts, payment.amount, key, None])
        for payout in sent.values():
            # What this pool takes says nothing about a payout that another one sent.
            if payout[3] is None and payout[2].split("/")[1] == key.split("/")[1]:
                payout[3] = fees
        arrived = self.fact(coin, "arrived")[0] or {}
        bid, bid_age = self.fact(coin, "bid")
        priced = bid is not None and bid_age < math.inf
        missing = []
        for txid, (ts, amount, _, fees) in awaited(memory, coin).items():
            payment = Payment(txid, ts, amount)
            # At the end of time, everything is late that has not arrived in full.
            if unconfirmed([payment], arrived, math.inf, fees or 0):
                missing.append(payment)
                continue
            row = (
                _utc(now),
                coin,
                str(arrived[txid][0]),
                txid,
                str(bid) if priced else "",
                _utc(now - bid_age) if priced else "",
            )
            memory["payouts"].append(dict(zip(COLUMNS, row, strict=True)))
        booked = self.booked(coin)
        for other, saved in memory["first"].items():  # at a former address or pool
            late = saved["state"] == "confirming" and saved["txid"] in booked
            if other != key and other.startswith(f"{coin}/") and late:
                memory["first"][other] = saved | {"state": "normal", "since": now}

        first = First(**memory["first"].get(key, {}))
        if first.state != "normal":
            self.often = (
                self.often or first.state != "mining" or coin == memory["mined"]
            )
        ours = [
            Payment(txid, ts, amount)
            for txid, (ts, amount, owner, _) in sent.items()
            if owner == key
        ]
        account = account and replace(account, payments=ours)
        threshold = account.threshold if account else 0
        first, texts = first_payout(first, account, threshold, booked, now, age)
        memory["first"][key] = asdict(first)
        self.facts[f"{coin}/first"] = (first, 0)
        for number, text in enumerate(texts):
            self.tell(f"first payout {key} {now:.0f} {number}", f"{coin}: {text}")

        stops = []
        for payment in unconfirmed(missing, {}, now):
            what = "it went to the former address"
            if payment in ours:
                if first.state != "normal":  # that has its own alert
                    continue
                stops.append(payment)
                what = "the coin is not mined until it has"
            self.wrong[f"unconfirmed {payment.txid[:16]}"] = (
                f"{coin}: a payout of {payment.amount:g} coins has not arrived in full "
                f"at the exchange within 24 hours; {what}"
            )
        self.facts[f"{coin}/unconfirmed"] = (stops, 0)
        memory["sent"][coin] = {  # earned() looks back two days
            txid: payout
            for txid, payout in sent.items()
            if txid not in booked or _age(now, payout[0]) <= 3 * DAY
        }

    # Samples and credited work

    def take_sample(self) -> None:
        """One in every hour of the clock, as the controller counts the mining time; in
        every run while a first payout is under way."""
        samples, coins = self.memory["samples"], {}
        same_hour = samples and samples[-1]["time"] // HOUR == self.now // HOUR
        if same_hour and not self.often:
            return
        ours = {f"w{card}" for card in self.cards}
        for coin in self.coins:
            seen = coins[coin] = {}
            pool, price = self.new(coin, "pool"), self.new(coin, "price")
            if pool:
                seen |= {"net_hs": pool.net_hs, "block_time": pool.block_time}
            if pool and price:
                seen |= {"bid": price, "usd_per_hs": score(1, pool, price, 0)}
            account, age = self.fact(coin, "account")
            first = self.fact(coin, "first")[0]
            if age > NEW_S or (account is None and first.seen):
                continue
            account = account or Account(0, 0, 0, 0, 0, {}, [])
            # The pool leaves out a worker that has been away for long.
            known = self.seen(coin, 8 * DAY, "hashes")
            hashes = {n: w.hashes for n, w in account.workers.items() if n in ours}
            seen |= {
                "credited": account.credited,
                "pending": account.pending,
                "accepted": account.accepted,
                "rejected": account.rejected,
                "hashes": (known[-1] if known else {}) | hashes,
                "account_age": round(age),  # of these figures: for bench.py
            }
        ran = dict(self.memory["running"])
        samples.append({"time": self.now, "ran": ran, "coins": coins})

    def restart(self, card) -> None:
        numbers = self.memory["restart"]
        numbers[str(card)] = max(int(self.now), numbers.get(str(card), 0) + 1)

    def trial(self, name: str) -> dict:
        return self.trials.get(name, GOOD)

    def set_trial(self, name: str, state: str, tries: int = 0, **more) -> None:
        self.trials[name] = {"state": state, "tries": tries, "at": self.now, **more}

    def end_trial(self, name: str, good: bool | None) -> None:
        if good:
            self.set_trial(name, "good")
        elif good is False:
            old = self.trial(name)
            income = old.get("income", False)
            self.set_trial(name, "paused", old["tries"] + 1, income=income)

    def is_due(self, name: str) -> bool:
        entry = self.trial(name)
        wait = WAITS_H[min(entry["tries"], len(WAITS_H) - 1)]
        waited = self.now - entry["at"] + 600  # the runs are not on the second
        return entry["state"] == "paused" and waited >= wait * HOUR

    def follow_work(self, profile: dict) -> None:
        """Judges the profile that ran until now, and each of its cards."""
        name, rate = profile["name"], self.facts["rates"][0].get(profile["name"])
        if not rate:
            return
        hours, entry = self.facts["hours"][0], self.trial(name)
        if _counted(hours)[1] >= STARVED_H:
            self.wrong["starved"] = (
                "research has left the miners too little CPU for 6 hours; from now on "
                "it counts"
            )
        rows = work(profile, hours, self.memory["samples"])
        since = max(entry["at"], self.since(profile["coin"]))
        rows = [row for row in rows if row.start >= since]
        if entry["state"] == "trial":
            good = judge(rows, rate["hs"], TRIAL_S)
            if good and entry.get("income"):
                good = self.earns_again(profile, entry, rows[-1].start)
            return self.end_trial(name, good)

        of_card = {}
        for card in self.cards:
            since = self.trial(f"{name} {card}")["at"]
            of_card[card] = [r for r in rows if r.card == card and r.start >= since]
        lately = {n: judge(of_card[n], rate["hs"], TRIAL_S) for n in self.cards}
        weak = [
            n for n in self.cards if judge(of_card[n], rate["hs"], WINDOW_S) is False
        ]
        no_income = self.earned_nothing(profile, rows, rate["hs"])
        if no_income or (weak and True not in lately.values()):
            self.set_trial(name, "paused", income=no_income)
            for card in self.cards:
                self.trials.pop(f"{name} {card}", None)
            return
        for card in self.cards:
            key = f"{name} {card}"
            if self.trial(key)["state"] == "trial":
                self.end_trial(key, lately[card])
            elif self.is_due(key):
                self.set_trial(key, "trial", self.trial(key)["tries"])
            elif card in weak:  # until now it was good
                self.set_trial(key, "trial", -1)
                self.restart(card)
        if not weak and judge(rows, rate["hs"], DAY, DAY, LITTLE) is False:
            self.wrong[f"less {name}"] = (
                f"the pool credited {name} less than {LITTLE:.0%} of its benchmarked "
                "work over the last 24 hours of mining, all cards added up; it goes on"
            )

    def balance(self, coin: str) -> float | None:
        account = self.new(coin, "account")
        return account and account.credited + account.pending

    def earned(self, coin: str, balance: float, since: float) -> float:
        """What has come in since the balance was that."""
        sent = self.memory["sent"][coin].values()
        paid = sum(amount for ts, amount, *_ in sent if ts > since)
        return self.balance(coin) + paid - balance

    def pool_found(self, coin: str, begin: float) -> bool:
        """Whether the pool has found a block since, and had an hour to share it out."""
        pool = self.fact(coin, "pool")[0]
        return pool is not None and any(
            begin < found < self.now - HOUR for found in pool.pool_blocks
        )

    def earned_nothing(self, profile: dict, rows: list[Work], hs: float) -> bool:
        """Two days with enough credited work, blocks of the pool, and nothing for us."""
        coin = profile["coin"]
        starts = [
            sample
            for sample in self.memory["samples"]
            if 2 * DAY <= self.now - sample["time"] <= 2 * DAY + 2 * HOUR
            and sample["time"] >= self.since(coin)
            and "credited" in sample["coins"].get(coin, {})
        ]
        if not starts or self.balance(coin) is None:
            return False
        begin, then = starts[-1]["time"], starts[-1]["coins"][coin]
        rows = [row for row in rows if row.start >= begin]
        if len({row.start for row in rows}) < 24 or not judge(rows, hs, WINDOW_S):
            return False
        if not self.pool_found(coin, rows[-1].start + HOUR):
            return False
        return self.earned(coin, then["credited"] + then["pending"], begin) <= DUST

    def earns_again(self, profile: dict, entry: dict, begin: float) -> bool | None:
        coin = profile["coin"]
        if self.balance(coin) is None:
            return None
        if entry.get("balance") is None:
            entry |= {"balance": self.balance(coin), "at": self.now}
        if self.earned(coin, entry["balance"], entry["at"]) > DUST:
            return True
        return False if self.pool_found(coin, begin + HOUR) else None

    # The choice

    def benchmark(self, block: dict) -> tuple[str | None, list[int] | None, str]:
        profile = self.profiles.get(block["profile"])
        if profile:
            running = profile["name"] == self.memory["running"]["profile"]
            reasons = eligible(profile, self.facts, self.now, running, rated=False)
        else:
            reasons = ["the profile to benchmark is not installed"]
        if reasons:
            return self.nothing(reasons)
        return profile["name"], block["cards"], "benchmark"

    def choose(self) -> tuple[str | None, list[int] | None, str]:
        """Profile, cards (None: all) and why."""
        ran = self.memory["running"]
        reasons, scores = {}, {}
        for name, profile in self.profiles.items():
            found = eligible(profile, self.facts, self.now, name == ran["profile"])
            if not found:
                scores[name] = self.average(profile)
            coin = f"{profile['coin']}: " if len(self.coins) > 1 else ""
            reasons[name] = [type(reason)(coin + reason) for reason in found]
        tried = {name for name in scores if self.trial(name)["state"] != "good"}
        fit = {name: value for name, value in scores.items() if name not in tried}
        current = None if ran["bench"] else ran["profile"]
        best = pick(current, fit, ran["since"], self.now)

        ready = {
            name: scores[name]
            for name in tried
            if self.trial(name)["state"] == "trial" or self.is_due(name)
        }
        name = max(ready, key=ready.get, default=None)
        # The other cards stand still during a trial, so it has to be worth it.
        if name and (best is None or scores[name] >= SWITCH * scores[best]):
            if self.trial(name)["state"] == "paused":
                self.memory["card"] += 1
                entry = self.trial(name)
                balance = self.balance(self.profiles[name]["coin"])
                income = entry.get("income", False)
                self.set_trial(
                    name, "trial", entry["tries"], income=income, balance=balance
                )
            return name, [self.one_card(self.cards)], "a trial on one card"
        if best is None:
            for name in self.profiles:
                if self.trial(name)["state"] != "good":
                    why = (
                        f"the pool credited {name} too little; the next trial will come"
                    )
                    reasons[name].append(Known(why))
            return self.nothing([text for texts in reasons.values() for text in texts])
        out = [n for n in self.cards if self.trial(f"{best} {n}")["state"] == "paused"]
        cards = [n for n in self.cards if n not in out] if out else None
        return best, cards, f"the best of {len(fit)} that may mine"

    def nothing(self, reasons: list[str]) -> tuple[None, None, str]:
        reasons = reasons or ["no profile is installed"]
        why = "; ".join(dict.fromkeys(reasons))
        for reason in reasons:
            if not isinstance(reason, Known):
                kind = re.sub(r"[\d.]+", "", reason)
                kind = "silence" if MISSING.search(reason) else kind
                self.wrong[f"nothing is mined: {kind}"] = f"nothing is mined: {why}"
        return None, None, why

    def average(self, profile: dict) -> float:
        """The mean of its scores in the last 24 hours."""
        coin = profile["coin"]
        past = self.seen(coin, DAY, "usd_per_hs")
        if not past:
            pool, price = self.fact(coin, "pool")[0], self.fact(coin, "price")[0]
            past = [score(1, pool, price, 0)]
        rate = self.facts["rates"][0][profile["name"]]["hs"]
        return rate * statistics.fmean(past) * (1 - profile["exchange"]["sell_fee"])

    def one_card(self, cards: list[int]) -> int:
        """The card of the last run, or the next one that nobody else uses."""
        last, doing = self.memory["card"], self.facts["doing"][0]
        cards = sorted(cards, key=lambda n: (n < last, n))
        card = min(cards, key=lambda n: doing.get(n) in ("used", "out"), default=0)
        self.memory["card"] = card
        return card

    # What else can be wrong

    def watch_shares(self, coin: str) -> None:
        """Restarts a miner without an accepted share for ten minutes: the restart looks
        the pool's address up again."""
        doing, mining = self.facts["doing"][0], self.memory["mining"]
        mining = {
            str(n): mining.get(str(n), self.now)
            for n in self.cards
            if doing.get(n) == "mining"
        }
        self.memory["mining"] = mining
        account, age = self.fact(coin, "account")
        if age > 60:
            return
        for card, since in mining.items():
            worker = account.workers.get(f"w{card}") if account else None
            last = max(since, worker.last_share if worker else 0)
            if abs(self.now - last) > 600:
                self.restart(card)
                mining[card] = self.now

    def watch_pools(self) -> None:
        for name, entry in self.trials.items():
            if entry["state"] == "good":
                continue
            profile, _, card = name.partition(" ")
            who = f"card {card} with {profile}" if card else profile
            what = f"the pool credited {who} less than half of its benchmarked work"
            if entry.get("income"):
                what = f"the pool found blocks for 48 hours and credited {who} nothing"
            self.wrong[f"too little {name}"] = (
                f"{what}; it gets a trial after 1, 2, 4, 8 and then every 12 hours"
            )
        ours = {f"w{card}" for card in self.cards}
        for coin in self.coins:
            account = self.fact(coin, "account")[0]
            for name, worker in account.workers.items() if account else ():
                if name not in ours and abs(self.now - worker.last_share) < DAY:
                    self.wrong[f"worker {coin}"] = (
                        f"{coin}: the pool lists a worker that is none of our cards"
                    )
            if account and (before := self.seen(coin, DAY, "accepted")):
                good = account.accepted - before[0]
                bad = account.rejected - self.seen(coin, DAY, "rejected")[0]
                if good >= 0 and good + bad >= 100 and bad > 0.05 * (good + bad):
                    self.wrong[f"rejected {coin}"] = (
                        f"{coin}: the pool rejects more than 5% of the shares"
                    )
            if height := self.fact(coin, "fork")[0]:
                self.wrong[f"fork {coin} {height}"] = (
                    f"{coin}: the chain's fork is set to block {height}; what is "
                    "mined after it has to be benchmarked before"
                )
            if coin in FORKING and self.silent(coin, "fork") >= 3 * DAY:
                self.wrong[f"no fork {coin}"] = (
                    f"{coin}: nobody has said for 3 days whether its fork is set"
                )
            if self.facts["key"][0] and self.fact(coin, "record")[0]:
                for text in warnings(self.silent(coin, "minimum")):
                    self.wrong[f"minimum {coin}"] = f"{coin}: {text}"

    def watch_rankings(self, coin: str | None) -> None:
        """Looks once a day for a coin that two sites rank higher for three days."""
        sites, age = self.facts.get("rankings", NEVER)
        if age == math.inf:
            return
        read = self.now - age
        gap = read - self.memory["ranked"]
        if not 0 <= gap < 23 * HOUR:  # once a day
            self.memory["ranked"] = read
            sites = list(sites.values())
            # A site that does not know our coin cannot say what is better.
            ours = [site.get(coin, math.inf) if coin else 0 for site in sites]
            installed = self.coins.keys() | self.mixed
            better = [
                name
                for name in set.intersection(*map(set, sites)) - installed
                if all(
                    site[name] > 0 and site[name] >= SWITCH * own
                    for site, own in zip(sites, ours, strict=True)
                )
            ]
            better.sort(key=lambda name: -min(site[name] for site in sites))
            days = self.memory["newcomers"] if 0 <= gap < 2 * DAY else {}
            self.memory["newcomers"] = {n: days.get(n, 0) + 1 for n in better}
        for name, days in self.memory["newcomers"].items():
            if days >= 3:
                self.wrong[f"newcomer {name}"] = (
                    f"{name[:30]} has paid 15% more than what is mined here for three "
                    "days, by two rankings, and is not installed"
                )
                return

    def look_at_leftovers(self, running: str | None) -> None:
        """Lists what is left at the pool of a coin that is not mined any more, and says
        when its owner may collect it by hand."""
        kept = self.memory["leftovers"]
        for name in kept.keys() - self.coins.keys():  # of former addresses
            if name in self.mixed:  # nobody checks an offer for it any more
                text = f"{name}: {kept[name]['balance']:g} coins are left at the pool"
                kept[name] |= {"flush": None, "text": text}
            elif not self.of_mixed(f"leftover {name}"):
                self.wrong[f"leftover {name}"] = kept[name]["text"]
        for coin, profile in self.coins.items():
            account, old = self.fact(coin, "account")[0], kept.get(coin, {})
            if not account or (coin == running and not old):
                continue
            days = POOL_KEEPS_DAYS.get(profile["pool"])
            shares = [worker.last_share for worker in account.workers.values()]
            before = old.get("last_share", 0)
            if days:
                # A worker may be listed without a share, and a rest without a date
                # has only the time when it was first seen.
                shares = [share for share in shares if share]
                if shares and old.get("expires") is None:
                    before = 0
            last = max([*shares, before]) or self.now
            if not old and shares and abs(self.now - last) < DAY:
                continue
            balance = account.credited + account.pending
            normal, offered = (
                old.get("normal", account.threshold),
                old.get("offered", 0),
            )
            # The owner may have lowered the threshold as he was told.
            answered = self.now - self.fact(coin, "account")[1]
            if answered > offered and account.threshold >= normal:
                if coin == running or balance <= DUST:
                    kept.pop(coin, None)
                    continue
            flush = None if coin == running else self.flush(coin, profile)
            # A pool may list only the workers of the last day: a rest first seen
            # without one has a last share of an unknown time.
            known = any(shares) or old.get("expires") is not None
            text = f"{coin}: {balance:g} coins are left at the pool"
            if account.threshold < normal:
                text += (
                    f"; set the payout threshold back to {normal:g} on its site once "
                    "they are paid"
                )
            elif flush:
                text += (
                    f"; to collect them, set the payout threshold to "
                    f"{flush['threshold']:g} on its site within 10 minutes, and back "
                    f"to {normal:g} once they are paid"
                )
            kept[coin] = {
                "balance": balance,
                "last_share": last,
                "expires": last + days * DAY if days and known else None,
                "normal": normal,
                "flush": flush,
                "offered": flush["until"] if flush else offered,
                "text": text,
            }
            if days and not known:
                self.wrong[f"leftover {coin}"] = (
                    f"{coin}: coins are left at the pool, and when it had its last "
                    f"share is not known; it keeps them for {days} days"
                )
            elif abs(self.now - last) >= (days - 14 if days else 30) * DAY:
                keeps = f"{days} days" if days else "a time it does not name"
                self.wrong[f"leftover {coin}"] = (
                    f"{coin}: coins are left at the pool without a share for a long "
                    f"time; it keeps them for {keeps}"
                )

    def flush(self, coin: str, profile: dict) -> dict | None:
        """The threshold that pays out the rest, if this very run says that it is safe."""
        account, pool = self.new(coin, "account", 60), self.new(coin, "pool", 60)
        if not account or not pool or payout_reasons(profile, self.facts):
            return None
        threshold = math.floor(account.credited * 100 - 1) / 100
        key, open_ = self.memory["accounts"][coin][0], awaited(self.memory, coin)
        arrived = not any(owner == key for _, _, owner, _ in open_.values())
        if not flush_ok(
            threshold,
            self.fact(coin, "minimum")[0],
            pool.payout_fee,
            True,
            self.new(coin, "address", 60),
            self.new(coin, "deposits", 60),
            arrived and self.fact(coin, "first")[0].state == "normal",
            self.fact(coin, "record")[0],
        ):
            return None
        return {"threshold": threshold, "until": self.now + 600}

    # Alerts

    def of_mixed(self, key: str) -> bool:
        """Whether an alert tells what is left of a coin whose profiles name two pools.
        The rest of a former address or pool has a name of the form coin/pool/digest."""
        kind, _, name = key.partition(" ")
        return kind == "leftover" and name.partition("/")[0] in self.mixed

    def tell(self, key: str, text: str) -> None:
        self.memory["alerts"].append({"key": key, "text": text, "at": self.now})

    def report(self) -> None:
        """An alert for everything that has gone wrong since the last run. The controller
        sends each key once a day; it must find it although it may be down for a while."""
        said = set()
        for topic, text in self.wrong.items():
            if topic not in self.memory["told"] and text not in said:
                said.add(text)
                self.tell(topic, text)
        self.memory["told"] = list(self.wrong)
        self.memory["alerts"] = [
            alert
            for alert in self.memory["alerts"]
            if abs(self.now - alert["at"]) < DAY / 2 and not self.of_mixed(alert["key"])
        ]


# --- asking


@dataclass(frozen=True)
class Question:
    site: str
    source: str
    every: float  # seconds
    ask: Callable
    args: tuple

    def identity(self) -> str:
        """An answer about another address or pair is not an answer to this question."""
        return hashlib.sha256(repr(self.args).encode()).hexdigest()[:16]


def questions(profiles, records, memory, kraken: Kraken | None) -> list[Question]:
    found = [Question("rankings", "rankings", DAY, sources.rankings, ())]
    coins = {profile["coin"]: profile for profile in profiles}
    for coin in mixed(profiles):  # nothing of it is asked
        del coins[coin]
    for coin, profile in coins.items():
        market, address = profile["exchange"], records.get(coin, {}).get("address")
        asset, pair = market["asset"], market["pair"]
        # The rest at a pool may be collected only right after a look at these two.
        soon = 0 if coin in memory["leftovers"] else HOUR

        def add(site, source, every, ask, *args, coin=coin):
            found.append(Question(site, f"{coin}/{source}", every, ask, args))

        if profile["pool"] == "luckypool":
            add("pool", "pool", 0, sources.luckypool, coin)
            if address:
                add("pool", "account", 0, sources.luckypool_account, coin, address)
            if not any(question.source == "own" for question in found):
                found.append(Question("pool", "own", 0, sources.own_address, (coin,)))
        elif profile["pool"] == "kryptex" and coin in sources.KRYPTEX_TICKERS:
            ticker = sources.KRYPTEX_TICKERS[coin]
            add("pool", "pool", 0, sources.kryptex, ticker)
            if address:
                add("pool", "account", 0, sources.kryptex_account, ticker, address)
            if not any(question.source == "own" for question in found):
                own = (coin, "kryptex")
                found.append(Question("pool", "own", 0, sources.own_address, own))
        add("kraken", "bid", 0, sources.kraken_bid, pair)
        add("kraken", "sells", HOUR, sources.kraken_can_sell, pair, asset)
        add("kraken", "depth", HOUR, sources.kraken_depth_usd, pair, NEAR)
        add("status", "deposits", soon, sources.kraken_deposits_ok, market["status"])
        add("second", "second", 0, sources.coinbase_bid, market["second"])
        if coin in FORKING:
            add("chain", "fork", DAY, sources.pearl_fork_height)
        if kraken and address:
            add("key", "minimum", HOUR, kraken.minimum, asset)
            add("key", "address", soon, kraken.address_ok, asset, address)
        if kraken and (open_ := awaited(memory, coin)):
            since = min(ts for ts, *_ in open_.values()) - DAY
            ask = lambda asset, since=since: kraken.arrived(asset, since)  # noqa: E731
            add("key", "arrived", 0, ask, asset)
    return found


def _due(question: Question, answers: dict, now: float) -> bool:
    """A failed question is asked again after a part of the usual time."""
    old = answers.get(question.source, {})
    if old.get("of") != question.identity():
        return True
    if "at" in old and _age(now, old["at"]) < question.every:
        return False
    return not 0 <= now - old["asked"] < question.every / 24


def ask_all(asked: list[Question]) -> dict:
    """The answers by source. All sites at once, each one question after another."""
    answers = {}

    def ask_site(site: str) -> None:
        for question in asked:
            if question.site == site and time.monotonic() < end:
                try:
                    answers[question.source] = question.ask(*question.args)
                except Missing as error:
                    print(f"{question.source}: {error}", file=sys.stderr)

    end = time.monotonic() + LIMIT_S
    sites = {question.site for question in asked}
    threads = [threading.Thread(target=ask_site, args=(s,), daemon=True) for s in sites]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    return dict(answers)


def _typed(source: str, value):
    """An answer as it was before it went into a file."""
    if value and source.endswith("/pool"):
        return Pool(**value)
    if value and source.endswith("/account"):
        workers = {name: Worker(**w) for name, w in value["workers"].items()}
        payments = [Payment(**p) for p in value["payments"]]
        return Account(**value | {"workers": workers, "payments": payments})
    return value


def _anonymous(workers: dict[str, dict]) -> dict[str, dict]:
    """A name that is not one of ours may hold anything, an address too. Of several such
    workers the one with the last share stays."""
    return {
        name if re.fullmatch(r"w\d+", str(name)) else "another": worker
        for name, worker in sorted(workers.items(), key=lambda w: w[1]["last_share"])
    }


def learn(asked: list[Question], answers: dict, memory: dict, now: float) -> None:
    """Keeps the good answers."""
    kept = memory["answers"]
    for question in asked:
        source, identity = question.source, question.identity()
        old = kept.get(source, {})
        new = {"of": identity, "asked": now}
        if old.get("of") == identity:
            new = old | new
        if source in answers:
            value = answers[source]
            # The pool also says of addresses it has paid that it does not know them.
            known = source.endswith("/account") and new.get("value")
            if value is not None or not known:
                value = asdict(value) if is_dataclass(value) else value
                if value and source.endswith("/account"):
                    value["workers"] = _anonymous(value["workers"])
                new |= {"at": now, "value": value}
        kept[source] = new


# --- files


def _utc(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(file: Path, text: str) -> None:
    temporary = file.with_name(f".{file.name}.tmp")
    temporary.write_text(text)
    temporary.chmod(0o644)  # wangcoin-status, bench.py and `forward` read them
    temporary.replace(file)


def _load(file: Path, default):
    """A JSON file, or `default` if it is missing, damaged or of another kind."""
    try:
        content = json.loads(file.read_text())
    except (OSError, ValueError):
        return default
    return content if isinstance(content, type(default)) else default


def _lines(file: Path, key: str) -> list[tuple[str, dict]]:
    """The whole lines of a .jsonl file that have `key`, as text and as what they say."""
    found = []
    for text in file.read_text().splitlines() if file.exists() else ():
        try:
            line = json.loads(text)
        except ValueError:
            continue
        if isinstance(line, dict) and key in line:
            found.append((text, line))
    return found


def booked(file: Path) -> list[dict]:
    """The lines of payouts.csv. One may have been typed by hand: a line that is no CSV
    is left out, and one that is too short gets empty fields."""
    found = []
    for line in (
        file.read_text(errors="replace").splitlines()[1:] if file.exists() else ()
    ):
        with contextlib.suppress(csv.Error, ValueError):  # ValueError: an empty line
            (values,) = csv.reader([line], strict=True)
            if values:
                values += [""] * len(COLUMNS)
                found.append(dict(zip(COLUMNS, values, strict=False)))
    return found


def _csv(rows: list[dict]) -> str:
    text = io.StringIO()
    writer = csv.DictWriter(text, COLUMNS, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return text.getvalue()


def run(root: Path, now: float) -> dict:
    """One run on the files below `root`. Returns the decision it wrote."""
    began, state = time.monotonic(), root / "var/lib/wangcoin"
    money, control = state / "money", state / "state"
    files = sorted(root.glob("opt/wangcoin/profiles/*/profile.json"))
    profiles = [json.loads(file.read_text()) for file in files]
    profiles = [profile for profile in profiles if profile["coin"]]  # not `fake`
    records = {
        coin: record
        for coin in {profile["coin"] for profile in profiles}
        if (record := _load(root / f"etc/wangcoin/payout/{coin}.json", {}))
        and str(record.get("address") or "").strip()
    }
    samples = _lines(money / "samples.jsonl", "time")
    memory = blank() | _load(money / "memory.json", {})
    memory |= {
        "first": _load(money / "first.json", {}),
        "leftovers": _load(money / "leftovers.json", {}),
        "payouts": booked(money / "payouts.csv"),
        "samples": [s for _, s in samples if _age(now, s["time"]) <= 8 * DAY],
    }
    try:
        kraken = Kraken.from_credentials()
    except Missing as error:
        print(error, file=sys.stderr)
        kraken = None

    asked = questions(profiles, records, memory, kraken)
    asked = [q for q in asked if _due(q, memory["answers"], now)]
    answers = ask_all(asked)
    if "own" in answers:
        _write(money / "own-addresses", answers["own"] + "\n")
    learn([q for q in asked if q.source != "own"], answers, memory, now)

    status = _load(control / "status.json", {})
    moment = now + time.monotonic() - began
    current = abs(moment - status.get("time", -math.inf)) <= 60
    doing = status.get("cards", {}) if current else {}
    hours = [line for _, line in _lines(control / "hours.jsonl", "hour")]
    hours = [line for line in hours if _age(now, line["hour"]) <= 8 * DAY]
    uuids = present_cards(hours, status)  # however old, it is newer than any hour
    local = {
        "profiles": profiles,
        "cards": sorted(int(file.name) for file in (state / "cards").glob("[0-9]*")),
        "rates": _load(control / "rates.json", {}),
        "bench": _load(control / "bench.json", []),
        "hours": of_present_cards(hours, uuids),
        "uuids": uuids,
        "doing": {int(n): card.get("doing") for n, card in doing.items()},
        "key": kraken is not None,
    }
    local |= {f"{coin}/record": record for coin, record in records.items()}
    facts = {name: (value, 0) for name, value in local.items()} | {
        source: (_typed(source, answer["value"]), _age(now, answer["at"]))
        for source, answer in memory["answers"].items()
        if "at" in answer
    }
    already, paid = len(memory["samples"]), len(memory["payouts"])
    decision = decide(facts, memory, now)

    # In this order nothing is lost if the program is killed in between; at worst the
    # next run repeats an alert. decide() forgets a payout some days after it is booked,
    # and the alerts of a first payout once first.json says so.
    if len(memory["payouts"]) > paid:
        _write(money / "payouts.csv", _csv(memory["payouts"]))
    _write(money / "leftovers.json", json.dumps(memory["leftovers"]) + "\n")
    own = {"first", "leftovers", "samples", "payouts"}  # in files of their own
    rest = {name: value for name, value in memory.items() if name not in own}
    _write(money / "memory.json", json.dumps(rest) + "\n")
    _write(money / "decision.json", json.dumps(decision) + "\n")
    _write(money / "first.json", json.dumps(memory["first"]) + "\n")
    if new := memory["samples"][already:]:
        lines = [text for text, _ in samples] + [json.dumps(sample) for sample in new]
        _write(money / "samples.jsonl", "\n".join(lines) + "\n")
    return decision


if __name__ == "__main__":
    made = run(Path("/"), time.time())
    print(f"{made['profile'] or 'nothing'}: {made['why']}")
