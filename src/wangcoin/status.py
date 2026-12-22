"""What every card does, what keeps it from mining, and where the payouts are.

Without an option it shows that. A registration keeps a card reserved until the job that
made it has ended.
"""

import argparse
import contextlib
import json
import math
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from wangcoin.cards import (
    Hold,
    Paths,
    counts,
    holds,
    lock_is_free,
    miner_unit,
    populated,
)
from wangcoin.market import booked, work

DAY = 86400
WORDS = {  # as in the controller's reasons
    "cgroup": "job in {}",
    "sticky": "held by {}",
    "unreadable": "a registration that cannot be read",
}
FIRST = {
    "mining": "the first one is still to come",
    "waiting": "mining is paused until the pool pays",
    "confirming": "mining is paused until it arrives at the exchange",
    "normal": "it has arrived",
}


def _load(file: Path) -> dict:
    """A JSON object, or {} if the file is missing or damaged."""
    try:
        content = json.loads(file.read_bytes())
    except (FileNotFoundError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def _text(file: Path) -> list[str]:
    try:
        return file.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return []


def _lines(file: Path) -> list[dict]:
    """The whole lines of a .jsonl file: the last one may be half written."""
    found = []
    for text in _text(file):
        with contextlib.suppress(ValueError):
            found.append(json.loads(text))
    return found


def _name(hold: Hold) -> str:
    """What --release takes as NAME."""
    names = {"cgroup": hold.label, "sticky": hold.target}
    return names.get(hold.kind, hold.path.name)


def _words(hold: Hold) -> str:
    return WORDS[hold.kind].format(_name(hold))


# --- reading


def read(p: Paths, profiles: Path, now: float) -> dict:
    """Everything that is shown, from the files of the controller and the market job."""
    state, money = p.state / "state", p.state / "money"
    status = _load(state / "status.json")
    seen_s = now - status["time"] if status else None
    # systemd removes the folder of the permits as soon as the controller ends.
    runs = seen_s is not None and abs(seen_s) <= 60 and (p.run / "permit").exists()
    hours, samples = _lines(state / "hours.jsonl"), _lines(money / "samples.jsonl")
    # Later ones are from before the clock was set back.
    samples = [sample for sample in samples if sample["time"] <= now]
    mined = _mined_today(hours, status.get("hour"), now)
    profile = _last_profile(samples, profiles)
    credited = _credited(profile, hours, samples, now)
    benchmark = _load(state / "rates.json").get(profile.get("name"), {})

    def reserved(where: str) -> list[str]:
        return [_words(hold) for hold in holds(p, where) if counts(p, hold)]

    cards = {}
    for minor in sorted(int(file.name) for file in (p.state / "cards").glob("[0-9]*")):
        entry = {"doing": "off", "why": "", "profile": None}
        if runs:
            entry["why"] = "the driver does not list it yet"
            entry |= status["cards"].get(str(minor), {})
        elif populated(p, f"/wangcoin.slice/{miner_unit(minor)}") is not False:
            entry["why"] = "its miner has not ended, or nobody can tell"
        mark = state / f"gpu-error/{minor}"
        error = [f"GPU error: {' '.join(_text(mark))}"] if mark.exists() else []
        cards[minor] = entry | {
            "notes": error + reserved(str(minor)),
            "error": bool(error),
            "mined_s": mined[minor],
            "hs": credited.get(minor),
        }
    return {
        "time": now,
        "zone": time.strftime("%Z", time.localtime(now)),
        "live_test": (p.state / "live-test").exists(),
        "enabled": (p.state / "enabled").exists(),
        "controller": runs,
        "seen_s": seen_s,
        "cards": cards,
        "maintenance": reserved("maintenance"),
        "rated": profile.get("name"),  # `hs` and the benchmark are of this profile
        "benchmark_hs": benchmark.get("hs"),
        "unpaid": _unpaid(samples, now),
        "last_payout": _last_payout(money / "payouts.csv"),
        "first": _load(money / "first.json"),
        "leftovers": _leftovers(money / "leftovers.json", now),
    }


def _mined_today(hours: list[dict], running: dict | None, now: float) -> Counter:
    """Card -> seconds. `running` is the controller's present hour. Where the time zone
    is not whole hours from UTC, the hour in which the day begins is left out."""
    midnight = time.mktime((*time.localtime(now)[:3], 0, 0, 0, 0, 0, -1))
    mined = Counter()
    for line in hours:
        if midnight <= line["hour"] <= now:
            mined[line["minor"]] += line["mining_s"]
    # The controller writes an ended hour just before it begins the next one.
    written = running and hours and hours[-1]["hour"] == running["hour"]
    if running and midnight <= running["hour"] <= now and not written:
        for minor, parts in running["cards"].items():
            mined[int(minor)] += parts["mining_s"]
    return mined


def _last_profile(samples: list[dict], profiles: Path) -> dict:
    ran = [sample["ran"]["profile"] for sample in samples if sample["ran"]["profile"]]
    return _load(profiles / ran[-1] / "profile.json") if ran else {}


def _credited(profile, hours, samples, now: float) -> dict[int, float]:
    """Card -> hashes per second of mining, as the pool counted them in the last day."""
    rows = work(profile, hours, samples) if profile else []
    mined, hashes = Counter(), Counter()
    for row in rows:
        if row.mined and now - row.start <= DAY:
            mined[row.card] += row.mined
            hashes[row.card] += row.hashes
    return {card: hashes[card] / mined[card] for card in mined}


def _unpaid(samples: list[dict], now: float) -> dict[str, dict]:
    """Coin -> the last balance that the pool gave."""
    found = {}
    for sample in samples:
        for coin, seen in sample["coins"].items():
            if "credited" in seen:
                balance = {name: seen[name] for name in ("credited", "pending")}
                found[coin] = balance | {"age": now - sample["time"]}
    return found


def _last_payout(file: Path) -> dict | None:
    """Skips what does not make sense: a line may have been typed by hand, to tell the
    market job about a payout."""
    for row in reversed(booked(file)):
        with contextlib.suppress(ValueError):
            when = datetime.fromisoformat(row["time"]).timestamp()
            amount = float(row["amount"])
            if 0 < amount < math.inf and row["coin"].strip() and row["txid"].strip():
                return {"time": when, "coin": row["coin"], "amount": amount}
    return None


def _leftovers(file: Path, now: float) -> dict[str, dict]:
    """The market job's text says how to have the rest paid out. That is safe only for
    minutes after its check: what the exchange finds too small is lost."""
    found = _load(file)
    for coin, left in found.items():
        # More than ten minutes: the clock was set back.
        if left["flush"] and not 0 < left["flush"]["until"] - now <= 600:
            left["flush"] = None
            left["text"] = (
                f"{coin}: {left['balance']:g} coins are left at the pool; wait for the "
                "next check before you collect them"
            )
    return found


# --- showing


def span(seconds: float) -> tuple[str, str]:
    for unit, size in (("days", DAY), ("h", 3600), ("min", 60)):
        if seconds >= 2 * size:
            return f"{seconds // size:.0f}", unit
    return f"{seconds:.0f}", "s"


def _ago(seconds: float) -> str:
    if seconds < 0:
        return "before the clock was set back"
    return f"{' '.join(span(seconds))} ago"


def _rate(hs: float) -> str:
    for unit in ("H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s"):
        if hs < 999.5:
            return f"{hs:.3g} {unit}"
        hs /= 1000
    return f"{hs:.3g} EH/s"


def render(data: dict) -> str:
    lines = []
    if data["live_test"]:
        lines.append("live test running")
    if not data["enabled"]:
        lines.append("mining is switched off (wangcoin-start switches it on)")
    if not data["controller"]:
        seen_s = data["seen_s"]
        seen = "" if seen_s is None else f", last seen {_ago(seen_s)}"
        lines.append(f"controller not running{seen}")
    if data["maintenance"]:
        by = ", ".join(data["maintenance"])
        lines.append(f"all cards are reserved for maintenance: {by}")
    lines += [_card(minor, card) for minor, card in data["cards"].items()]

    head = f"mined since midnight {data['zone']}"
    if data["rated"]:
        head += f", and what the pool credited to {data['rated']} in 24 h"
    lines += ["", f"{head}:"]
    for minor, card in data["cards"].items():
        line = f"card {minor}  {card['mined_s'] / 3600:.1f} h"
        if card["hs"] is not None:
            line += f"  {_rate(card['hs'])}"
            if benchmark := data["benchmark_hs"]:
                line += f", {card['hs'] / benchmark:.0%} of the benchmark"
        elif data["rated"]:
            line += "  not known yet"
        lines.append(line)
    return "\n".join([*lines, "", *_money(data)]) + "\n"


def _card(minor: int, card: dict) -> str:
    doing, why = card["doing"], card["why"]
    if card["profile"]:
        doing += f" {card['profile']}"
    more = [note for note in card["notes"] if note not in why]
    text = "; ".join(filter(None, [why, *more]))
    line = f"card {minor}  {doing}" + (f": {text}" if text else "")
    if card["error"]:
        line += f" (to clear it: wangcoin-status --clear-error {minor})"
    return line


def _money(data: dict) -> list[str]:
    """Coins only: what they are worth changes too fast to be right here."""
    now, lines = data["time"], []
    for coin, left in data["unpaid"].items():
        total = left["credited"] + left["pending"]
        parts = f"{left['credited']:g} credited, {left['pending']:g} pending"
        lines.append(f"unpaid: {total:g} {coin} ({parts}), {_ago(left['age'])}")
    if not lines:
        lines.append("unpaid: not known yet")

    text = "none yet"
    if last := data["last_payout"]:
        text = f"{last['amount']:g} {last['coin']}, {_ago(now - last['time'])}"
    lines.append(f"last payout: {text}")

    for key, first in data["first"].items():
        coin, pool, digest = key.split("/")
        state, text = first["state"], FIRST[first["state"]]
        if first["blind"]:
            text = "but paused until the pool answers again"
        if state in ("waiting", "confirming"):
            state += f" since {_ago(now - first['since'])}"
        where = f"{coin} at {pool}"
        if sum(other.startswith(f"{coin}/{pool}/") for other in data["first"]) > 1:
            where += f", address hash {digest[:6]}"
        lines.append(f"first payout of {where}: {state}, {text}")

    for left in data["leftovers"].values():
        text = left["text"]
        if left["flush"]:
            number, unit = span(left["flush"]["until"] - now)
            text += f" (this holds for {number} more {unit})"
        lines.append(f"{text}; {_kept(left['expires'], now)}")
    return lines


def _kept(expires: float | None, now: float) -> str:
    if expires is None:
        return "it does not say how long it keeps them"
    if expires <= now:
        return "its time for them is over"
    number, unit = span(expires - now)
    return f"it keeps them for {number} more {unit}"


# --- changing


def release(p: Paths, where: str, name: str | None = None) -> int:
    folder, what = p.state / "holds" / where, f"card {where}"
    if where == "maintenance":
        what = where
    found = holds(p, where)
    if any(hold.path == folder for hold in found):
        text = f"the registrations of {what} cannot be listed; is there such a card?"
        print(text, file=sys.stderr)
        return 1
    found = [hold for hold in found if name in (None, _name(hold))]
    for hold in found:
        odd = f" ({hold.path.name})" if hold.kind == "unreadable" else ""
        print(f"{what}: releases {_words(hold)}{odd}")
    if not found:
        print(f"{what} has no registration" + (f" named {name}" if name else ""))
    for hold in found:
        hold.path.unlink(missing_ok=True)
    if where != "maintenance" and _is_locked(p, where):
        print(
            f"{what}: a process holds its lock. That cannot be released: the card stays "
            "used until that process ends."
        )
    elif found:
        print(
            "What still runs there goes on, and the card is mined on once it has been "
            "unused for ten minutes."
        )
    return 0 if found else 1


def _is_locked(p: Paths, minor: str) -> bool:
    """Whether anybody but our own miner holds the card's lock."""
    miner = populated(p, f"/wangcoin.slice/{miner_unit(int(minor))}")
    return not miner and not lock_is_free(p.state / "cards" / minor)


def clear_error(p: Paths, minor: str) -> int:
    mark = p.state / "state/gpu-error" / minor
    if not mark.exists():
        print(f"card {minor} has no GPU error")
        return 1
    text = " ".join(_text(mark))
    mark.unlink()
    print(
        f"card {minor}: cleared {text}. The card is mined on once it has been unused for "
        "ten minutes."
    )
    return 0


def main(argv, p: Paths | None = None, profiles=Path("/opt/wangcoin/profiles")) -> int:
    p = p or Paths()
    parser = argparse.ArgumentParser(prog="wangcoin-status", description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--release",
        nargs="+",
        metavar=("CARD", "NAME"),
        help="drop the registrations of a card, or only the one with this name. CARD can "
        "also be `maintenance`, which reserves all cards",
    )
    options.add_argument(
        "--clear-error",
        metavar="CARD",
        help="let a card mine again that was taken out after a GPU error",
    )
    options.add_argument("--json", action="store_true", help="for programs")
    args = parser.parse_args(argv)
    drop, clear = args.release, args.clear_error
    if drop and (len(drop) > 2 or not re.fullmatch("[0-9]+|maintenance", drop[0])):
        parser.error("--release takes the number of a card and at most one name")
    if clear is not None and not re.fullmatch("[0-9]+", clear):
        parser.error("--clear-error takes the number of a card")

    if not (p.state / "cards").is_dir():
        print("wangcoin is not installed", file=sys.stderr)
        return 1
    try:
        if drop:
            return release(p, *drop)
        if clear:
            return clear_error(p, clear)
        data = read(p, profiles, time.time())
    except OSError as error:
        print(f"wangcoin-status: {error}", file=sys.stderr)
        return 1
    print(json.dumps(data) if args.json else render(data).rstrip("\n"))
    return 0
