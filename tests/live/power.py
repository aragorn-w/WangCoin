#!/usr/bin/python3 -I
"""Logs what the power supplies deliver and what the cards draw, for a run that somebody
attends.

usage: power.py log [--every 3]
       power.py cards [LOG]
       power.py highest [LOG]

log      Writes a line every few seconds, to the terminal and to a new file in
         local/live-results/, until Ctrl-C. The supplies are read here, from the sensors
         that `supplies` in the installed host.json names; without that key, from those
         of the driver corsairpsu. The cards are the controller's own samples, taken from
         its status.json: every 3 seconds while a miner runs, else every 30. Nothing
         here opens a GPU.
cards    Says which card hangs on which supply, from the steps in their load when one
         card at a time starts or stops, and how large the steps were. It does not say
         it when something else changed at the same time. Rely on it only after two
         steps, such as a start and a stop: by chance one could mislead.
highest  The highest load of each supply and the highest temperature of each card.

Without LOG the newest one is read.
"""

import argparse
import contextlib
import glob
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from wangcoin.market import _lines, _load  # noqa: E402

LOGS = REPO / "local/live-results"
OLD_S = 30  # the controller writes its status every 3 seconds
SAMPLE_S = 40  # so old can its sample of the cards be right after the last miner ended
OF_CARD = ("doing", "profile", "power", "temp", "throttle")

IDLE_W, BUSY_W = 100, 200  # a card draws less without a miner, and more with one
STEP_W = 200  # smaller steps say nothing: a card can get 75 W through its slot
WINDOW_S = 60  # that are compared, before and after a step
SETTLE_S = 10  # until the load is steady
LEAST = 5  # readings in a window
OTHERS = 0.2  # of the step: so much may all other cards together change meanwhile
# How much the supplies may give more for the step than the card says it takes. They and
# the card measure differently, and the fans and the processor go along.
FITS = (0.75, 1.3)
# What comes through the slot may be from the other supply. Its own one still gives most.
MOST = 0.7


class Refused(Exception):
    pass


def clock(when: float) -> str:
    return time.strftime("%a %H:%M:%S %Z", time.localtime(when))


# --- the log


def of_driver(root: Path) -> dict[str, list]:
    """The sensors of the total power, named by the USB path of their supply: the kernel
    can number hwmon anew at every start."""
    found = {}
    for folder in sorted((root / "sys/class/hwmon").glob("hwmon*")):
        with contextlib.suppress(OSError):  # it may go away at this moment
            if (folder / "name").read_text().strip() != "corsairpsu":
                continue
            usb = re.search(r"/(\d+-[\d.]+):", str(folder.resolve()))
            found[usb[1] if usb else folder.name] = [
                str(label).replace("_label", "_input")
                for label in folder.glob("power*_label")
                if label.read_text().strip() == "power total"
            ]
    return found


def loads(root: Path) -> dict[str, float | None]:
    """What each supply delivers, in W; None: it cannot be read."""
    supplies = _load(root / "etc/wangcoin/host.json", {}).get("supplies")
    if supplies:
        files = {entry["name"]: glob.glob(entry["sensor"]) for entry in supplies}
    else:
        files = of_driver(root)
    found = {}
    for name, candidates in files.items():
        try:
            (file,) = candidates
            load = int(Path(file).read_text()) / 1e6
        except (OSError, ValueError):
            load = 0
        found[name] = load if load > 0 else None  # this host runs on it
    return found


def cards(root: Path, now: float) -> dict[str, dict]:
    """What the controller has seen of each card; {} if it does not answer."""
    status = _load(root / "var/lib/wangcoin/state/status.json", {})
    if abs(now - status.get("time", 0)) > OLD_S:
        return {}
    return {
        number: {key: card.get(key) for key in OF_CARD}
        for number, card in status["cards"].items()
    }


def shown(line: dict) -> str:
    parts = [
        f"{name} {'?' if watts is None else f'{watts:.0f} W'}"
        for name, watts in line["supplies"].items()
    ]
    for number, card in line["cards"].items():
        if card["power"] is None:
            parts.append(f"card {number} ?")
            continue
        slow = " slowed down" if card["throttle"] else ""
        parts.append(f"card {number} {card['power']:.0f} W {card['temp']} C{slow}")
    if not line["cards"]:
        parts.append("no answer from the controller")
    return f"{clock(line['time'])}  " + "  ".join(parts)


def log(root: Path, folder: Path, every: float, sleep=time.sleep) -> Path:
    if not loads(root):
        raise Refused("there is no power supply with a sensor")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    file = folder / f"power-{stamp}.jsonl"
    with file.open("x") as out:
        try:
            while True:
                now = time.time()
                line = {"time": now, "supplies": loads(root), "cards": cards(root, now)}
                print(json.dumps(line), file=out, flush=True)
                print(shown(line), flush=True)
                sleep(every)
        except KeyboardInterrupt:
            print(f"\n{file}")
    return file


# --- which card hangs on which supply


@dataclass(frozen=True)
class Step:
    """A miner that starts or stops, and what it did to the supplies."""

    card: str
    time: float
    own: float  # W, below zero for a stop
    loads: dict[str, float]
    why: str | None  # why it does not say on which supply the card is


def names(lines: list[dict], kind: str) -> list[str]:
    """All supplies or cards that are somewhere in the log."""
    return sorted({name for line in lines for name in line[kind]})


def steps(lines: list[dict]) -> list[Step]:
    found = []
    for card in names(lines, "cards"):
        moves = []  # last reading before a step, first one after it
        busy = since = None  # what the card was at last, and when that was
        for line in lines:
            watts = draw(line, card)
            if watts is None or IDLE_W <= watts < BUSY_W:
                continue
            if busy is not None and busy != (watts >= BUSY_W):
                if moves and since - moves[-1][1] < SETTLE_S + WINDOW_S:
                    moves[-1][1] = line["time"]  # it goes up and down: one step in all
                else:
                    moves.append([since, line["time"]])
            busy, since = watts >= BUSY_W, line["time"]
        found += [measure(lines, card, *move) for move in moves]
    return [step for step in found if step]


def draw(line: dict, card: str) -> float | None:
    return line["cards"].get(card, {}).get("power")


def measure(lines: list[dict], card: str, begin: float, end: float) -> Step | None:
    """`begin`: the last reading before the step; `end`: the first one after it. None:
    the step was too small, or the card was busy or idle for a moment only."""

    def window(start: float) -> list[dict]:
        return [line for line in lines if start <= line["time"] <= start + WINDOW_S]

    before, after = window(begin - SAMPLE_S - WINDOW_S), window(end + SETTLE_S)

    def change(value) -> float | None:
        middles = []
        for part in (before, after):
            values = [w for line in part if (w := value(line)) is not None]
            if len(values) < LEAST:
                return None
            middles.append(statistics.median(values))
        return middles[1] - middles[0]

    own = change(lambda line: draw(line, card))
    given = {
        name: change(lambda line, name=name: line["supplies"].get(name))
        for name in names(lines, "supplies")
    }
    if own is None or None in given.values():
        return Step(card, begin, own or 0, {}, "too few readings before or after it")
    if abs(own) < STEP_W:
        return None
    why, parts = None, [watts / own for watts in given.values()]
    others = {
        name: change(lambda line, name=name: draw(line, name))
        for name in names(lines, "cards")
        if name != card
    }
    if None in others.values():
        why = "nobody knows what the other cards did at that time"
    elif sum(map(abs, others.values())) > OTHERS * abs(own):
        said = ", ".join(f"card {n} {watts:+.0f} W" for n, watts in others.items())
        why = f"other cards changed at the same time ({said})"
    elif sum(parts) < FITS[0] or sum(map(abs, parts)) > FITS[1]:
        why = "the supplies did not change by as much, so something else did as well"
    elif max(parts) < MOST * sum(parts):
        why = "both supplies share it"
    return Step(card, begin, own, given, why)


def supply_of(found: list[Step]) -> tuple[str | None, str]:
    """The supply of the card with these steps, or None and why it is not clear."""
    if not found:
        return None, "no usable start or stop of it is in this log"
    clear = [step for step in found if not step.why]
    on = {max(s.loads, key=lambda n, s=s: s.loads[n] / s.own) for s in clear}
    if len(on) == 1:
        return on.pop(), ""
    return None, "its steps do not agree" if on else "no step of it can be used"


def which(lines: list[dict]) -> list[str]:
    said, found = [], steps(lines)
    if not names(lines, "cards"):
        raise Refused("the log says nothing about the cards: no controller has run")
    if len(names(lines, "supplies")) < 2:
        raise Refused("the log has only one power supply: nothing to choose from")
    for card in names(lines, "cards"):
        ours = [step for step in found if step.card == card]
        supply, why = supply_of(ours)
        if all(draw(line, card) is None for line in lines):
            why = "the controller did not say what it draws"
        text = f"on {supply}" if supply else f"not clear: {why}"
        if supply and sum(not step.why for step in ours) == 1:
            text += ", by one step only: watch another one to be sure"
        said.append(f"card {card}: {text}")
        for step in ours:
            parts = [f"{name} {watts:+.0f} W" for name, watts in step.loads.items()]
            parts = [f"card {step.own:+.0f} W", *parts] if parts else []
            if step.why:
                parts.append(f"not counted: {step.why}")
            said.append(f"  {clock(step.time)}  " + ", ".join(parts))
    return said


# --- the highest values


def highest(lines: list[dict]) -> list[str]:
    said, of = [], f"of {len(lines)} readings"
    for name in names(lines, "supplies"):
        read = [(line["supplies"].get(name), line["time"]) for line in lines]
        good = [entry for entry in read if entry[0] is not None]
        text = f"{max(good)[0]:.0f} W at {clock(max(good)[1])}" if good else "nothing"
        said.append(f"{name}: {text}; {len(lines) - len(good)} {of} failed")
    for card in names(lines, "cards"):
        read = [(line["cards"].get(card, {}), line["time"]) for line in lines]
        good = [entry for entry in read if entry[0].get("temp") is not None]
        if not good:
            said.append(f"card {card}: nothing is known")
            continue
        top, when = max(good, key=lambda entry: entry[0]["temp"])
        watts = max(entry["power"] for entry, _ in good)
        slowed = sum(bool(entry["throttle"]) for entry, _ in good)
        said.append(
            f"card {card}: {top['temp']} C at {clock(when)}; up to {watts:.0f} W; "
            f"slowed down in {slowed} {of}"
        )
    return said


def main(argv: list[str], root: Path = Path("/"), folder: Path = LOGS) -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("log")
    one.add_argument("--every", type=float, default=3, metavar="SECONDS")
    for name in ("cards", "highest"):
        commands.add_parser(name).add_argument("log", nargs="?", type=Path)
    args = parser.parse_args(argv)

    if args.command == "log":
        log(root, folder, args.every)
        return
    file = args.log or max(folder.glob("power-*.jsonl"), default=None)
    lines = [line for _, line in _lines(file, "cards")] if file else []
    if not lines:
        raise Refused(f"there is no log in {args.log or folder}")
    print("\n".join((which if args.command == "cards" else highest)(lines)))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (Refused, OSError) as error:
        sys.exit(f"power.py: {error}")
