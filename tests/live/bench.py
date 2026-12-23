#!/usr/bin/python3 -I
"""Compares miners by what the pool credits them for, while they earn.

usage: bench.py plan PROFILE... [--hours 6] [--rounds 2] [--cards 0,1]
       bench.py trial PROFILE --card N [--card M ...] [--minutes 10] [--apart 7]
       bench.py report [PROFILE...] [--days 7]
       bench.py accept PROFILE [--days 7]
       bench.py clear

It starts no miner: `plan` and `trial` only write a timetable, state/bench.json. The
market job follows it, if every check of the payouts passes, and the controller mines.
Run it as the user of the controller, who owns that folder.

plan    All cards run the first profile for some hours, then the next one, and in the
        next round in the opposite order. So each profile runs on each card, and what
        changes slowly, such as the temperature of the room, does the same to all.
        Before the first payout the market job pauses mining; the plan runs on meanwhile.
trial   One card, some minutes, for somebody who watches. The other cards stand still.
        With several cards they begin one after the other, `apart` minutes apart, so that
        each one's share of the power shows; the minutes count from the last one's start.
report  What the pool credited per second of mining, compared with the first profile.
        What the miner itself says is the middle one of the rates in its journal, hour by
        hour, so look there if it seems odd. Of a trial, which has no whole hour, it can show the
        shares, but only until the first payout has arrived: the market job then takes
        one sample an hour.
accept  Makes the credited rate the one by which the market job judges the profile, and
        chooses if several have one. Then they should come from the same cards: one card
        is faster than another. A profile without a rate is not mined outside a plan.
clear   Ends a plan or a trial. The market job looks every 5 minutes, so the next one
        can be written some minutes later.

The pool knows a card by its worker name (w0, w1, ...), whatever miner runs there, so only
the time says which miner did the work. What counts are whole hours of the clock in which
one profile ran, from the market job's samples and the controller's hours. The first hour
of a profile is left out: it has shares of the miner before. So is an hour if the card
did not mine all of it and all of the next one, whatever the reason: the controller counts
by the clock and the pool is asked some minutes later, so nobody could say how long the
card mined for what the pool credited. The pool counts the accepted shares of all cards together; here they are divided
by credited work, so those of one card, and the error that follows from them, are close
but not exact.
"""

import argparse
import itertools
import json
import math
import re
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from wangcoin.cards import miner_unit  # noqa: E402
from wangcoin.market import (  # noqa: E402
    DAY,
    HOUR,
    MARK_S,
    VALID_S,
    _lines,
    _load,
    _write,
    of_present_cards,
    present_cards,
    work,
)

STATE = "var/lib/wangcoin/state"
POWER_LOGS = REPO / "local/live-results"  # of power.py
WARM_S = HOUR / 2  # that a profile must have run when an hour begins
WHOLE_S = HOUR - 60  # of mining, in an hour without a break
FRESH_S = 60  # the pool's figures in a sample; older ones are of another hour, too
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
# Not a part of a number that is written another way, such as 1.2e+02 or 1,200.
FIGURE = re.compile(r"(?<![\w.,+-])(\d+(?:\.\d+)?) ?([kmgtpe]?)h/s(?!/)", re.IGNORECASE)


class Refused(Exception):
    pass


def clock(when: float) -> str:
    return time.strftime("%a %H:%M %Z", time.localtime(when))


# --- the timetable


def installed(root: Path, name: str) -> dict:
    profile = _load(root / "opt/wangcoin/profiles" / name / "profile.json", {})
    if profile.get("name") != name or not profile.get("coin"):
        raise Refused(f"no profile {name} is installed that earns something")
    return profile


def one_coin(profiles: list[dict]) -> None:
    if len({profile["coin"] for profile in profiles}) > 1:
        raise Refused("hashes of different coins cannot be compared")


def all_cards(root: Path) -> list[int]:
    folder = root / "var/lib/wangcoin/cards"
    return sorted(int(file.name) for file in folder.glob("[0-9]*"))


def timetable(root: Path) -> Path:
    file = root / STATE / "bench.json"
    if not file.parent.is_dir():
        raise Refused("wangcoin is not installed")
    return file


def write_plan(root: Path, blocks: list[dict], now: float) -> None:
    file = timetable(root)
    last = max((block["to"] for block in _load(file, [])), default=0)
    if last > now:
        raise Refused(f"there is a plan until {clock(last)}; `clear` ends it")
    decision = _load(root / "var/lib/wangcoin/money/decision.json", {})
    if last and decision.get("until", 0) - VALID_S <= last:
        raise Refused(
            "the market job has yet to see that the last plan is over, or both would "
            "count as one run: try again in five minutes"
        )
    if odd := {n for block in blocks for n in block["cards"]} - {*all_cards(root)}:
        raise Refused(f"there is no card {min(odd)}")
    _write(file, json.dumps(blocks) + "\n")


def clear(root: Path, now: float) -> None:
    file = timetable(root)
    begun = [block for block in _load(file, []) if block["from"] < now]
    blocks = [block | {"to": min(block["to"], now)} for block in begun]
    _write(file, json.dumps(blocks) + "\n")


def plan(root: Path, names, cards, hours: int, rounds: int, now: float) -> list[dict]:
    """Blocks begin with an hour of the clock, as only whole ones count."""
    if len(set(names)) < len(names):
        raise Refused("a profile is named twice")
    if hours < 2 or rounds < 1:
        raise Refused("at least one round of 2 hours: the first hour does not count")
    one_coin([installed(root, name) for name in names])
    order = [n for turn in range(rounds) for n in (names, names[::-1])[turn % 2]]
    size, start = hours * HOUR, math.ceil(now / HOUR) * HOUR
    cards = cards or all_cards(root)
    blocks = [
        {"profile": name, "cards": cards, "from": begin, "to": begin + size}
        for name, begin in zip(order, itertools.count(start, size), strict=False)
    ]
    blocks[-1]["to"] += HOUR  # as an hour counts only if the next one is mined, too
    write_plan(root, blocks, now)
    return blocks


def trial(
    root: Path, name: str, cards: list[int], minutes: int, now: float, apart: int = 7
) -> list[dict]:
    """One block for each card that joins: the market job takes the one of the moment."""
    installed(root, name)
    if len(set(cards)) < len(cards):
        raise Refused("a card is named twice")
    if 60 * minutes < MARK_S:
        raise Refused(
            f"a trial takes at least {MARK_S // 60} minutes: the market job looks only "
            "every 5 minutes"
        )
    if len(cards) > 1 and 60 * apart < MARK_S:
        raise Refused(
            f"cards join at least {MARK_S // 60} minutes apart: the market job looks "
            "only every 5 minutes"
        )
    if 60 * (minutes + (len(cards) - 1) * apart) > 24 * HOUR:
        raise Refused("a trial ends within a day: `plan` is for whole hours")
    starts = [now + 60 * apart * count for count in range(len(cards))]
    ends = [*starts[1:], starts[-1] + 60 * minutes]
    blocks = [
        {"profile": name, "cards": cards[: count + 1], "from": begin, "to": end}
        for count, (begin, end) in enumerate(zip(starts, ends, strict=True))
    ]
    write_plan(root, blocks, now)
    return blocks


# --- what was measured


@dataclass(frozen=True)
class Hour:
    """One card in one hour of a benchmark."""

    card: int
    begin: float  # of the two samples of the market job it is measured with
    end: float
    whole: bool  # it mined all of this hour and the next; only then the rest counts
    hashes: float  # credited by the pool
    shares: float  # accepted by the pool
    counts: tuple[int, int]  # accepted and rejected ones of all cards
    temp: int | None
    throttle_s: int


def began_anew(coin: str, samples: list[dict], begin: float, end: float) -> bool:
    """Whether the pool has set one of its counters back in this time."""
    seen = [s["coins"].get(coin, {}) for s in samples if begin <= s["time"] <= end]
    return any(
        now["accepted"] < then["accepted"]
        or now["rejected"] < then["rejected"]
        or any(now["hashes"].get(n, 0) < hashes for n, hashes in then["hashes"].items())
        for then, now in itertools.pairwise(one for one in seen if "accepted" in one)
    )


def measured(profile: dict, hours: list[dict], samples: list[dict]) -> list[Hour]:
    """The hours of a profile in benchmarks. market.work() finds them, once it is told
    that they are the usual ones and the others are the benchmark."""
    turned = [s | {"ran": s["ran"] | {"bench": not s["ran"]["bench"]}} for s in samples]
    marks = {}  # the samples that market.work() uses
    for sample in samples:
        if sample["time"] % HOUR <= MARK_S:
            marks.setdefault(sample["time"] // HOUR, sample)
    lines = {(line["hour"] // HOUR, line["minor"]): line for line in hours}
    found = []
    for row in work(profile, hours, turned):
        number = row.start // HOUR
        before, after = marks[number], marks[number + 1]
        # The card may have stopped just before the second sample: the next hour shows it,
        # when it is over.
        line, later = lines[number, row.card], lines.get((number + 1, row.card))
        if row.start - after["ran"]["since"] < WARM_S or not later:
            continue
        used = any(one["used_s"] + one["held_idle_s"] for one in (line, later))
        then, now = (s["coins"][profile["coin"]] for s in (before, after))
        gained = {n: h - then["hashes"].get(n, 0) for n, h in now["hashes"].items()}
        counts = tuple(now[n] - then[n] for n in ("accepted", "rejected"))
        if began_anew(profile["coin"], samples, before["time"], after["time"]):
            continue
        if max(one.get("account_age", math.inf) for one in (then, now)) > FRESH_S:
            continue
        part = row.hashes / (sum(gained.values()) or 1)
        found.append(
            Hour(
                card=row.card,
                begin=before["time"],
                end=after["time"],
                whole=min(line["mining_s"], later["mining_s"]) >= WHOLE_S and not used,
                hashes=row.hashes,
                shares=part * counts[0],
                counts=counts,
                temp=line["temp_max"],
                throttle_s=line["throttle_s"],
            )
        )
    return found


class Tally:
    """Some hours of one card, added up."""

    def __init__(self, hours: list[Hour]):
        self.hours = hours
        self.mined = sum(hour.end - hour.begin for hour in hours)
        self.shares = sum(hour.shares for hour in hours)
        self.hs = sum(hour.hashes for hour in hours) / self.mined
        # Shares come by chance: where n are expected, n +- sqrt(n) come.
        self.sd = self.hs / math.sqrt(self.shares) if self.shares else 0.0
        if self.hs and not self.shares:
            self.sd = math.inf


def by_card(hours: list[Hour]) -> dict[int, Tally]:
    hours = [hour for hour in hours if hour.whole]
    cards = sorted({hour.card for hour in hours})
    return {n: Tally([hour for hour in hours if hour.card == n]) for n in cards}


def mean(tallies: list[Tally]) -> tuple[float, float]:
    """The rate of a card and its error. Every card counts the same, however long it
    mined, because one may be faster than another."""
    hs = statistics.fmean(tally.hs for tally in tallies)
    return hs, math.hypot(*(tally.sd for tally in tallies)) / len(tallies)


def read(root: Path, names: list[str], days: float, now: float):
    """The hours and samples of the last days, and the profiles asked for; without a
    name, those that ran in a benchmark, in the order of their first run."""
    state = root / "var/lib/wangcoin"

    def recent(file: Path, key: str) -> list[dict]:
        lines = [line for _, line in _lines(file, key)]
        return [line for line in lines if now - days * DAY <= line[key] <= now]

    hours = recent(state / "state/hours.jsonl", "hour")
    uuids = present_cards(hours, _load(state / "state/status.json", {}))
    hours = of_present_cards(hours, uuids)
    samples = recent(state / "money/samples.jsonl", "time")
    ran = [s["ran"]["profile"] for s in samples if s["ran"]["bench"]]
    profiles = [installed(root, n) for n in names or dict.fromkeys(filter(None, ran))]
    if not profiles:
        raise Refused(f"no benchmark ran in the last {days:g} days")
    one_coin(profiles)
    return hours, samples, profiles


def own_figure(card: int, begin: float, end: float) -> float | None:
    """The rate the miner itself writes to its journal: the middle one of all."""
    argv = ["journalctl", "--namespace=wangcoin", "-q", "-o", "cat", "-g", "h/s"]
    argv += ["-u", miner_unit(card), f"--since=@{begin:.0f}", f"--until=@{end:.0f}"]
    done = subprocess.run(argv, capture_output=True, text=True, errors="replace")
    found = [
        float(number) * 1000 ** " kmgtpe".index(unit.lower() or " ")
        for number, unit in FIGURE.findall(COLOUR.sub("", done.stdout))
    ]
    return statistics.median(found) if found else None


def watts(logs: Path) -> list[tuple[float, dict]]:
    """Time and cards from every log of power.py."""
    files = sorted(logs.glob("power-*.jsonl"))
    lines = [line for file in files for _, line in _lines(file, "cards")]
    return [(line["time"], line["cards"]) for line in lines]


# --- saying it


def rate(hs: float, sd: float = 0.0) -> str:
    text = f"{hs / 1e12:.4g} TH/s"
    return f"{text} +-{sd / hs:.1%}" if sd else text


def describe(card: int, tally: Tally, first: str, base, own, power) -> str:
    """`base`: the same card with the `first` profile, if it has mined with that."""
    parts = [rate(tally.hs, tally.sd)]
    if base and base.hs:
        parts.append(f"{tally.hs / base.hs:.1%} of {first}")
    parts.append(f"{tally.mined / HOUR:.1f} h, about {tally.shares:.0f} shares")
    said = [own(card, hour.begin, hour.end) for hour in tally.hours]
    if said := [hs for hs in said if hs]:
        parts.append(f"the miner's journal says {rate(statistics.median(said))}")
    used = [
        cards[str(card)]["power"]
        for when, cards in power
        if any(hour.begin <= when < hour.end for hour in tally.hours)
        and cards.get(str(card), {}).get("doing") == "mining"
        and cards[str(card)]["power"] is not None
    ]
    if used:
        parts.append(f"{statistics.fmean(used):.0f} W")
    if temps := [hour.temp for hour in tally.hours if hour.temp is not None]:
        parts.append(f"up to {max(temps)} C")
    throttled = sum(hour.throttle_s for hour in tally.hours)
    parts.append(f"slowed down for {throttled} s")
    return f"  card {card}: " + ", ".join(parts)


def last_run(profile: dict, samples: list[dict]) -> str:
    """What the pool counted in its last run, which may be a short trial."""
    unknown = (
        "what the pool counted in its last run alone is not known: it was not asked in "
        "time, or another miner may have run right before"
    )

    def counts(sample: dict) -> dict | None:
        seen = sample["coins"].get(profile["coin"], {})
        fresh = "accepted" in seen and seen.get("account_age", math.inf) <= FRESH_S
        return seen if fresh else None

    runs = [
        sample
        for sample in samples
        if sample["ran"]["bench"] and sample["ran"]["profile"] == profile["name"]
    ]
    since = runs[-1]["ran"]["since"] if runs else 0.0
    earlier = [sample for sample in samples if sample["time"] <= since]
    if (
        not earlier
        or not (then := counts(earlier[-1]))
        or not (now := counts(runs[-1]))
    ):
        return unknown
    if earlier[-1]["ran"]["profile"]:  # its last shares may have come in since
        return unknown
    # There is a sample when a run begins, but not for the first miner of all.
    if earlier[-1]["time"] < since:
        mined = any(sample["ran"]["profile"] for sample in earlier)
        if mined or then["accepted"] or then["rejected"]:
            return unknown
    accepted, rejected = (now[n] - then[n] for n in ("accepted", "rejected"))
    if began_anew(profile["coin"], samples, earlier[-1]["time"], runs[-1]["time"]):
        return "the pool began to count from zero during its last run"
    credited = [n for n, h in now["hashes"].items() if h > then["hashes"].get(n, 0)]
    return (
        f"in its last run, from {clock(since)}, the pool accepted {accepted} shares, "
        f"rejected {rejected}, and credited work to {', '.join(credited) or 'no card'}"
    )


def ranking(found: dict[str, dict[int, Tally]]) -> list[str]:
    """`found`: profile -> its cards. Only cards that all of them mined on count."""
    common = sorted(set.intersection(*(set(cards) for cards in found.values())))
    if not common:
        return ["No ranking: there is no card on which all of them have mined yet."]
    means = {n: mean([cards[c] for c in common]) for n, cards in found.items()}
    order = sorted(means, key=lambda name: -means[name][0])
    lines = [f"By credited work on cards {', '.join(map(str, common))}:"]
    lines += [f"{n}. {x}: {rate(*means[x])}" for n, x in enumerate(order, 1)]
    for better, worse in itertools.combinations(order, 2):
        (high, sd), (low, other) = means[better], means[worse]
        limit = 2 * math.hypot(sd, other)
        if high - low < limit:
            lines.append(
                f"{better} and {worse} cannot be told apart: they differ by less than "
                f"twice their combined error, {rate(limit)}. Take the one with the "
                "lower fee, or let the plan run on."
            )
    return lines


def report(root: Path, names, days, now, own, logs: Path) -> str:
    hours, samples, profiles = read(root, names, days, now)
    power, lines, found = watts(logs), [], {}
    first = profiles[0]["name"]
    for profile in profiles:
        rows = measured(profile, hours, samples)
        cards = by_card(rows)
        lines.append(profile["name"])
        if not cards:
            lines += ["  no hour counts yet", f"  {last_run(profile, samples)}", ""]
            continue
        found[profile["name"]] = cards
        base = found.get(first, {})
        lines += [describe(n, cards[n], first, base.get(n), own, power) for n in cards]
        counts = {row.begin: row.counts for row in rows}.values()
        accepted, rejected = (sum(numbers) for numbers in zip(*counts, strict=True))
        broken = sum(not row.whole for row in rows)
        lines += [
            f"  all cards: {rejected / ((accepted + rejected) or 1):.1%} of the shares "
            f"rejected; {broken} hours left out for a break in them or the next one",
            f"  {last_run(profile, samples)}",
            "",
        ]
    if len(found) > 1:
        lines += ranking(found)
    return "\n".join(lines).rstrip() + "\n"


def accept(root: Path, name: str, days: float, now: float) -> tuple[dict, list[int]]:
    """Writes the rate. Returns it and the cards it comes from."""
    hours, samples, (profile,) = read(root, [name], days, now)
    cards = by_card(measured(profile, hours, samples))
    if not cards:
        raise Refused(f"no hour of {name} counts yet")
    hs, sd = mean(list(cards.values()))
    if not 0 < sd < math.inf:
        raise Refused(f"the pool has credited no share of {name}")
    file = root / STATE / "rates.json"
    entry = {"hs": hs, "rel_sd": sd / hs, "when": now}
    _write(file, json.dumps(_load(file, {}) | {name: entry}) + "\n")
    return entry, list(cards)


def main(argv: list[str], root: Path = Path("/")) -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("plan")
    one.add_argument("profiles", nargs="+", metavar="PROFILE")
    one.add_argument("--hours", type=int, default=6)
    one.add_argument("--rounds", type=int, default=2)
    one.add_argument("--cards", type=lambda text: [int(n) for n in text.split(",")])
    one = commands.add_parser("trial")
    one.add_argument("profile", metavar="PROFILE")
    one.add_argument("--card", type=int, required=True, action="append")
    one.add_argument("--minutes", type=int, default=10)
    one.add_argument("--apart", type=int, default=7, metavar="MINUTES")
    one = commands.add_parser("report")
    one.add_argument("profiles", nargs="*", metavar="PROFILE")
    one.add_argument("--days", type=float, default=7)
    one = commands.add_parser("accept")
    one.add_argument("profile", metavar="PROFILE")
    one.add_argument("--days", type=float, default=7)
    commands.add_parser("clear")
    args, now = parser.parse_args(argv), time.time()

    if args.command == "report":
        text = report(root, args.profiles, args.days, now, own_figure, POWER_LOGS)
        print(text, end="")
    elif args.command == "accept":
        entry, cards = accept(root, args.profile, args.days, now)
        said = rate(entry["hs"], entry["hs"] * entry["rel_sd"])
        cards = ", ".join(map(str, cards))
        print(f"{args.profile}: {said} per card, the mean of cards {cards}")
        print("A plan that still runs goes on; `clear` ends it.")
    elif args.command == "clear":
        clear(root, now)
        print("no plan any more; the market job sees it within 5 minutes")
    else:
        if args.command == "plan":
            blocks = plan(root, args.profiles, args.cards, args.hours, args.rounds, now)
        else:
            blocks = trial(root, args.profile, args.card, args.minutes, now, args.apart)
        for block in blocks:
            cards = ", ".join(map(str, block["cards"]))
            begin, end = clock(block["from"]), clock(block["to"])
            print(f"{begin} to {end}  {block['profile']} on {cards}")
        print(
            "The market job looks every 5 minutes, so each begins and ends up to that\n"
            "much later. After the last one only accepted profiles are mined."
        )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (Refused, OSError) as error:
        sys.exit(f"bench.py: {error}")
