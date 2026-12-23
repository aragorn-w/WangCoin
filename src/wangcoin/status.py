"""What every card does, what keeps it from mining, and where the payouts are.

Without an option it shows that. A registration keeps a card reserved until the job that
made it has ended.
"""

import argparse
import contextlib
import dataclasses
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from wangcoin.cards import (
    UUID,
    Hold,
    Paths,
    counts,
    dpkg_busy,
    gpu_minors,
    holds,
    is_nobodys,
    live_claims,
    lock_is_free,
    miner_unit,
    nobodys_lock,
    own_jobs,
    populated,
)
from wangcoin.controller import (
    SAMPLER,
    SAMPLER_S,
    Facts,
    run,
    used_reason,
    wolf_registered,
)
from wangcoin.market import booked, of_present_cards, present_cards, work

DAY = 86400
ZEROS = "GPU-" + "-".join("0" * length for length in (8, 4, 4, 4, 12))
HOST = {"pid": 0xEFFFFFFC, "cgroup": 0xEFFFFFFB}  # its namespaces: proc_ns.h
RETRY_S = 5  # that --free waits for the samples of others
FRESH_S = 20  # the controller writes its status every 3 s, and after 13 s at worst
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
    uuids = present_cards(hours, status)
    credited = _credited(profile, of_present_cards(hours, uuids), samples, now)
    benchmark = _load(state / "rates.json").get(profile.get("name"), {})

    def reserved(where: str) -> list[str]:
        return [_words(hold) for hold in holds(p, where) if counts(p, hold)]

    cards, uuids = {}, {minor: uuid for uuid, minor in gpu_minors(p).items()}
    for minor in sorted(int(file.name) for file in (p.state / "cards").glob("[0-9]*")):
        entry = {"doing": "off", "why": "", "profile": None}
        if runs:
            entry["why"] = "the driver does not list it yet"
            entry |= status["cards"].get(str(minor), {})
        elif populated(p, f"/wangcoin.slice/{miner_unit(minor)}") is not False:
            entry["why"] = "its miner has not ended, or nobody can tell"
        mark = state / f"gpu-error/{uuids.get(minor)}"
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
        "supplies": status.get("supplies") if runs else None,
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
    lines += [_supply(supply) for supply in data["supplies"] or ()]
    if data["supplies"] == []:
        lines.append("nobody watches the power supplies (`supplies` in host.json)")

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


def _supply(supply: dict) -> str:
    text = "not read yet"
    if supply["why"]:
        text = f"cannot be read, so no miner may run on its cards: {supply['why']}"
    elif supply["load"] is not None:
        text = f"{supply['load']} W of {supply['watts']} W"
    cards = ", ".join(map(str, supply["cards"])) or "none"
    return f"power supply {supply['name']} (cards: {cards})  {text}"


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


# --- free cards


def users(p: Paths, claims: Path, now: float) -> dict[str, tuple[int, str | None]]:
    """Every card's UUID -> its number, and who uses it apart from our own miner.

    By the controller's rules. What other processes do on a card it says itself; the rest
    is looked up here, so that a job counts from the moment it has registered. The job
    that asks does not count, nor does a pause or the announcement of whisper-job's pause
    file: they keep others away, but use no card. Takes no lock of a card: a miner or the
    controller could meet it."""
    present = (p.run / "permit").exists()  # as in read()
    status = _load(p.state / "state/status.json") if present else {}
    runs = present and abs(now - status.get("time", math.inf)) <= FRESH_S
    sample, why = None, "the controller does not answer"
    if not present:  # it would take another sampler for maintenance and stop all miners
        sample, why = _sample(p)
        end = time.monotonic() + RETRY_S
        # Maintenance holds it shared. Else somebody has asked at the same moment.
        while why == "maintenance" and time.monotonic() < end:
            if "READ" in _locks(p)[_place(p.state / "sampler")]:
                break
            time.sleep(random.uniform(0.05, 0.3))
            sample, why = _sample(p)
    cards = gpu_minors(p)  # after the sample: before it the driver may not know them
    held = {
        where: [hold for hold in holds(p, where) if counts(p, hold)]
        for where in (*map(str, cards.values()), "maintenance")
    }
    own = own_jobs(p, (hold for found in held.values() for hold in found))
    held = {
        where: [hold for hold in found if not is_nobodys(hold, own)]
        for where, found in held.items()
    }
    # After the registrations: gpu-yield takes all of its locks before it writes one.
    locks = _locks(p)
    bad = not runs and not sample
    if "READ" in locks[_place(p.state / "sampler")]:
        bad, why = True, "maintenance"
    live = live_claims(claims, p.boot_id)
    wolf_waits = "wolf" in live and not wolf_registered(p, held)
    facts = Facts(
        lock_free={},
        holds=held,
        claims=live,
        paused=False,
        dpkg=dpkg_busy(p) or dpkg_busy(p),  # twice as well
        sample=sample or {"gpus": {uuid: {"pids": []} for uuid in cards}},
        bad_samples=2 if bad else 0,
        sample_why=why,
        miner_pids={},
        wolf_waits_s=math.inf if wolf_waits else None,
    )

    def user(uuid: str, minor: int) -> str | None:
        try:
            kinds = locks[_place(p.state / f"cards/{minor}")]
        except FileNotFoundError:
            return "wangcoin has no lock file for it (install.py update)"
        mined = populated(p, f"/wangcoin.slice/{miner_unit(minor)}")
        if mined is None or mined and not runs:
            return "its miner has not ended, or nobody can tell"
        free = kinds <= ({"WRITE"} if mined else set())
        facts.lock_free[minor] = free or nobodys_lock(p, minor, own)
        reason = used_reason(minor, uuid, facts)
        if reason or not runs:
            return reason
        return status.get("used", {}).get(uuid, "the controller does not know it yet")

    in_order = sorted(cards.items(), key=lambda card: card[1])
    return {uuid: (minor, user(uuid, minor)) for uuid, minor in in_order}


def _locks(p: Paths) -> defaultdict[tuple, set[str]]:
    """The place of every file with a lock -> READ, WRITE. Read twice: the kernel gives
    the list in pieces, and leaves one lock out if another goes in between."""
    text = p.locks.read_text() + p.locks.read_text()
    found = defaultdict(set)
    for kind, major, minor, inode in re.findall(
        r"(READ|WRITE) +-?\d+ ([0-9a-f]+):([0-9a-f]+):(\d+) ", text
    ):
        found[int(major, 16), int(minor, 16), int(inode)].add(kind)
    return found


def _place(file: Path) -> tuple[int, int, int]:
    at = file.stat()
    return os.major(at.st_dev), os.minor(at.st_dev), at.st_ino


def _sample(p: Paths) -> tuple[dict | None, str]:
    """One sample of the GPUs, or why there is none. `timeout` ends the sampler, and with
    it its lock, even if this program is killed. -B: root would leave files behind."""
    argv = ["timeout", "-k", "1", str(SAMPLER_S)]
    argv += [sys.executable, "-IB", str(SAMPLER), str(p.state)]
    quiet = {"stdin": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    errors = (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError)
    with contextlib.suppress(*errors):
        done = run(argv, SAMPLER_S + 2, stdout=subprocess.PIPE, text=True, **quiet)
        sample = json.loads(done.stdout)
        if done.returncode == 0 and sample["ok"] is True and "gpus" in sample:
            return sample, ""
        if sample["ok"] is False:
            return None, sample["why"]
    return None, "the sampler gave no answer"


def _begins_a_uuid(name: str) -> bool:
    filled = name + ZEROS[len(name) :]
    return len(name) > len("GPU-") and bool(re.fullmatch(f"GPU-{UUID}", filled))


def free(p: Paths, host: Path, names: list[str]) -> int:
    if any(os.stat(f"/proc/self/ns/{x}").st_ino != HOST[x] for x in HOST):
        raise OSError("in a container it cannot see who has a card")
    if not os.path.lexists(p.state) and populated(p, "/wangcoin.slice") is False:
        # GPU jobs run, and there are no miners. The files have this name after an
        # uninstallation that has yet to finish.
        p = dataclasses.replace(p, state=p.state.with_name(f"{p.state.name}.kept"))
        if not (p.state / "cards").is_dir():
            print("wangcoin is not installed", file=sys.stderr)
            return 69
    try:
        claims = json.loads(host.read_text())["claims"]
        path = os.fsencode(claims)
        if not path.startswith(b"/") or b"\0" in path:
            raise ValueError("claims is not a full path")
    except (LookupError, TypeError, ValueError) as error:
        raise OSError(f"{host}: {type(error).__name__}: {error}") from None
    found = users(p, Path(claims), time.time())
    if not names:
        unused = [uuid for uuid, (_, reason) in found.items() if reason is None]
        print("".join(f"{uuid}\n" for uuid in unused), end="")
        return 0 if unused else 1
    lines = {}
    for name in names:
        fits = [uuid for uuid in found if uuid.startswith(name)]
        if len(fits) > 1:
            print(f"{name} is the beginning of more than one card", file=sys.stderr)
            return 64
        if not fits:
            lines[name] = f"{name}: the driver lists no such card"
            continue
        minor, reason = found[fits[0]]
        if reason is not None:
            lines.setdefault(minor, f"card {minor} ({name}): {reason}")
    print("".join(f"{line}\n" for line in lines.values()), end="", file=sys.stderr)
    return 1 if lines else 0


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


def clear_error(p: Paths, card: str) -> int:
    """`card`: its number, or the beginning of its UUID with or without GPU-."""
    folder, listed = p.state / "state/gpu-error", gpu_minors(p)
    uuid = f"GPU-{card.removeprefix('GPU-')}"
    if card.isdigit() and len(card) < 8:
        uuids = {str(number): uuid for uuid, number in listed.items()}
        if card not in uuids:
            print(f"the driver lists no card {card}, or does not say its UUID yet")
            return 1
        uuid = uuids[card]
    known = {*listed, *(file.name for file in folder.iterdir())}
    if len(fits := [name for name in known if name.startswith(uuid)]) > 1:
        print(f"{card} is the beginning of more than one UUID")
        return 1
    if not fits or not (mark := folder / fits[0]).exists():
        print(f"card {card} has no GPU error")
        return 1
    text = " ".join(_text(mark))
    mark.unlink()
    print(
        f"card {card}: cleared {text}. The card is mined on once it has been unused for "
        "ten minutes."
    )
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(64, f"{self.format_usage()}{self.prog}: {message}\n")


def main(
    argv,
    p: Paths | None = None,
    profiles=Path("/opt/wangcoin/profiles"),
    host=Path("/etc/wangcoin/host.json"),
) -> int:
    p = p or Paths()
    parser = Parser(prog="wangcoin-status", description=__doc__)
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
        help="let a card mine again that was taken out after a GPU error. CARD is its "
        "number, or the first 8 characters of its UUID, as in the alert: after a restart "
        "of the host the numbers can be others",
    )
    options.add_argument(
        "--free",
        action="extend",
        nargs="+",
        metavar="UUID",
        help="whether these cards are free apart from miners, for scripts that want a "
        "card for themselves. Start the job with gpu-job then: a miner leaves the card as "
        "soon as that asks for it, but it keeps no other job away. The beginning of a "
        "UUID will do if it fits one card. Ends with 0 if all of them are free, else with "
        "1 and the reasons on standard error; with 64 if it was called wrongly; with 69 "
        "if wangcoin is not installed: then there are no miners, and nvidia-smi tells. A "
        "card is not free if there is any doubt. What the GPU job that asks has reserved "
        "does not count, but its processes on the card do. Nor does whisper-job's pause "
        "file, which only announces work. A process that was started without gpu-job can take half a minute to be seen",
    )
    options.add_argument(
        "--list-free",
        action="store_true",
        help="print the UUIDs of all cards that are free in this sense. Ends with 0 if "
        "there is one, else with 1; with 69 as above",
    )
    options.add_argument("--json", action="store_true", help="for programs")
    args = parser.parse_args(argv)
    drop, clear = args.release, args.clear_error
    if drop and (len(drop) > 2 or not re.fullmatch("[0-9]+|maintenance", drop[0])):
        parser.error("--release takes the number of a card and at most one name")
    if clear is not None and not re.fullmatch("[0-9]{1,7}", clear):
        begin = clear.removeprefix("GPU-")
        if len(begin) < 8 or not _begins_a_uuid(f"GPU-{begin}"):
            parser.error(
                "--clear-error takes a card's number, or 8 characters of its UUID"
            )
    if not all(map(_begins_a_uuid, args.free or ())):
        parser.error("--free takes UUIDs of cards: GPU-...")

    asks = args.list_free or args.free is not None
    if not asks and not (p.state / "cards").is_dir():
        print("wangcoin is not installed", file=sys.stderr)
        return 1
    try:
        if drop:
            return release(p, *drop)
        if clear:
            return clear_error(p, clear)
        if asks:
            return free(p, host, args.free or [])
        data = read(p, profiles, time.time())
    except OSError as error:
        print(f"wangcoin-status: {error}", file=sys.stderr)
        return 1
    print(json.dumps(data) if args.json else render(data).rstrip("\n"))
    return 0
