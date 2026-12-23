"""The comparison of miners. The market job and the controller are played by World, which
runs the market job's real decisions."""

import importlib.util
import json
import math
import time
from pathlib import Path

import pytest
from test_market import HOUR, HS, NOON, OPAL, World, make

FILE = Path(__file__).resolve().parents[1] / "live/bench.py"
spec = importlib.util.spec_from_file_location("bench", FILE)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

A, B, C = (make(f"pearl-{letter}") for letter in "abc")
NAMES = [profile["name"] for profile in (A, B, C)]


class Bench:
    """An installed host, and a World that writes its files."""

    def __init__(self, root: Path, *profiles, **options):
        self.root = root
        self.world = World(*profiles, **options)
        self.world.rates = {}
        self.fast = {}  # profile -> its credited work compared with HS
        self.weak = {}  # card -> the same
        self.temp, self.throttle_s = 60, 0
        for folder in ("state", "money", "cards"):
            (root / "var/lib/wangcoin" / folder).mkdir(parents=True)
        for card in self.world.cards:
            (root / f"var/lib/wangcoin/cards/{card}").touch()
        for profile in profiles:
            folder = root / "opt/wangcoin/profiles" / profile["name"]
            folder.mkdir(parents=True)
            (folder / "profile.json").write_text(json.dumps(profile))

    @property
    def state(self) -> Path:
        return self.root / "var/lib/wangcoin/state"

    def json(self, name: str):
        return json.loads((self.state / name).read_text())

    def pass_minutes(self, minutes: int, step: int = 5) -> None:
        """The market job runs every few minutes and reads the timetable from its file."""
        world = self.world
        for _ in range(minutes // step):
            running = (world.decision or {}).get("profile")
            speed = self.fast.get(running, 1.0)
            world.quality = {n: speed * self.weak.get(n, 1.0) for n in world.cards}
            if (self.state / "bench.json").exists():
                world.bench = self.json("bench.json")
            world.wait(60 * step)
        self.write()

    def write(self) -> None:
        world = self.world
        more = {"temp_max": self.temp, "throttle_s": self.throttle_s}
        more |= {"used_s": 0, "held_idle_s": 0}
        lines = [json.dumps(line | more) for line in world.hours]
        (self.state / "hours.jsonl").write_text("\n".join(lines) + "\n")
        lines = map(json.dumps, world.memory["samples"])
        money = self.root / "var/lib/wangcoin/money"
        (money / "samples.jsonl").write_text("\n".join(lines) + "\n")
        (money / "decision.json").write_text(json.dumps(world.decision))

    def plan(self, names=NAMES, cards=None, hours=3, rounds=2) -> list[dict]:
        return bench.plan(self.root, names, cards, hours, rounds, self.world.now)

    def report(self, *names, own=lambda *_: None, days=7) -> str:
        root, now = self.root, self.world.now
        return bench.report(root, list(names), days, now, own, root / "logs")


@pytest.fixture
def abc(tmp_path):
    return Bench(tmp_path, A, B, C)


# --- the timetable


def test_a_plan_has_every_profile_on_all_cards_in_turn(abc):
    abc.world.now = NOON + 1234
    blocks = abc.plan()
    assert [block["profile"][-1] for block in blocks] == list("abccba")
    assert all(block["cards"] == [0, 1, 2, 3] for block in blocks)
    assert blocks[0]["from"] == NOON + HOUR  # the next whole hour
    lengths = [(block["to"] - block["from"]) // HOUR for block in blocks]
    assert lengths == [3, 3, 3, 3, 3, 4]  # the last hour cannot count
    follow = zip(blocks, blocks[1:], strict=False)
    assert all(one["to"] == other["from"] for one, other in follow)
    assert abc.json("bench.json") == blocks
    assert (abc.state / "bench.json").stat().st_mode & 0o777 == 0o644


def test_the_market_job_follows_a_plan(abc):
    abc.plan(hours=2)
    seen = []
    for _ in range(13):
        abc.pass_minutes(60)
        seen.append((abc.world.decision["profile"], abc.world.decision["cards"]))
    assert [name and name[-1] for name, _ in seen] == [*"abbccccbbaaa", None]
    assert all(cards == [0, 1, 2, 3] for name, cards in seen if name)


def test_a_trial_is_one_card_for_some_minutes(abc):
    abc.world.now = NOON + 100
    blocks = bench.trial(abc.root, "pearl-b", [2], 10, abc.world.now)
    begin = NOON + 100
    assert blocks == [
        {"profile": "pearl-b", "cards": [2], "from": begin, "to": begin + 600}
    ]
    assert abc.json("bench.json") == blocks
    abc.pass_minutes(5)
    assert abc.world.decision["cards"] == [2]
    abc.pass_minutes(5)
    assert abc.world.decision["profile"] is None


def test_a_trial_in_which_cards_join_one_after_the_other(abc):
    """So that each one's share of the power shows. The minutes count from the last."""
    begin = abc.world.now = NOON + 100
    blocks = bench.trial(abc.root, "pearl-b", [2, 0, 3], 30, begin, apart=7)
    assert {b["profile"] for b in blocks} == {"pearl-b"}
    assert [(b["cards"], b["from"] - begin, b["to"] - begin) for b in blocks] == [
        ([2], 0, 420),
        ([2, 0], 420, 840),
        ([2, 0, 3], 840, 840 + 1800),
    ]
    seen, runs = [], set()
    for _ in range(9):  # a look every five minutes, as the market job does
        abc.pass_minutes(5)
        seen.append(abc.world.decision["cards"])
        if seen[-1]:
            assert abc.world.decision["profile"] == "pearl-b"
            runs.add(abc.world.memory["running"]["since"])
    assert seen[:3] == [[2], [2, 0], [2, 0, 3]] and seen[7] == [2, 0, 3]
    assert abc.world.decision["profile"] is None
    assert len(runs) == 1  # one run for the market job, whoever joins


def test_how_far_apart_does_not_matter_for_one_card(abc):
    blocks = bench.trial(abc.root, "pearl-b", [2], 7, NOON, apart=0)
    assert blocks == [
        {"profile": "pearl-b", "cards": [2], "from": NOON, "to": NOON + 420}
    ]


def test_report_of_a_trial_with_several_cards(tmp_path):
    """One run for the report, too."""
    host = Bench(tmp_path, A, normal=False)
    host.pass_minutes(5)
    bench.trial(host.root, "pearl-a", [1, 2, 3], 10, host.world.now + 100)
    host.pass_minutes(60)
    text = host.report("pearl-a")
    assert "accepted 44 shares, rejected 0," in text
    assert text.endswith("credited work to w1, w2, w3\n")


@pytest.mark.parametrize(
    "cards, minutes, apart", [([2, 0, 3], 60, 690), ([2], 1440, 7), ([2], 1440, 9999)]
)
def test_a_trial_may_take_a_whole_day(abc, cards, minutes, apart):
    blocks = bench.trial(abc.root, "pearl-b", cards, minutes, NOON, apart=apart)
    assert blocks[-1]["to"] - blocks[0]["from"] == 24 * 3600


def test_clear_in_the_middle_of_a_trial_with_several_cards(abc):
    begin = NOON + 100
    first, second, _ = bench.trial(abc.root, "pearl-b", [2, 0, 3], 30, begin)
    bench.clear(abc.root, begin + 500)
    assert abc.json("bench.json") == [first, second | {"to": begin + 500}]


@pytest.mark.parametrize(
    "cards, minutes, apart",
    [
        ([1, 1], 10, 7),
        ([1, 2, 1], 10, 7),
        ([0, 1], 10, 6),
        ([0, 1], 6, 7),
        ([0], 6, 7),
        ([0, 1], 10, 0),
    ],
)
def test_a_trial_that_makes_no_sense(abc, cards, minutes, apart):
    with pytest.raises(bench.Refused):
        bench.trial(abc.root, "pearl-a", cards, minutes, NOON, apart)
    assert not (abc.state / "bench.json").exists()


@pytest.mark.parametrize(
    "refused, why",
    [
        (lambda x: x.plan(["pearl-a", "pearl-x"]), "no profile pearl-x"),
        (lambda x: x.plan(["pearl-a", "fake"]), "no profile fake"),
        (lambda x: x.plan(["./pearl-a"]), "no profile ./pearl-a"),
        (lambda x: x.plan(["pearl-a", "pearl-a"]), "twice"),
        (lambda x: x.plan(["pearl-a", "opal-x"]), "different coins"),
        (lambda x: x.plan(["pearl-a"], cards=[0, 7]), "no card 7"),
        (lambda x: x.plan(["pearl-a"], hours=1), "first hour"),
        (lambda x: x.plan(["pearl-a"], rounds=0), "one round"),
        (lambda x: bench.trial(x.root, "pearl-a", [7], 10, NOON), "no card 7"),
        (lambda x: bench.trial(x.root, "pearl-a", [0, 7], 10, NOON), "no card 7"),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0], 0, NOON),
            "^a trial takes at least 7 minutes: the market job looks only every 5 minutes$",
        ),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0], 6, NOON),
            "^a trial takes at least 7 minutes: the market job looks only every 5 minutes$",
        ),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0, 1], 10, NOON, 6),
            "7 minutes apart",
        ),
        (lambda x: bench.trial(x.root, "pearl-a", [0], 1441, NOON), "within a day"),
        (lambda x: bench.trial(x.root, "pearl-a", [0], 10**309, NOON), "within a day"),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0, 1], 10, float(NOON), 10**309),
            "within a day",
        ),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0, 1, 2], 7, NOON, 720),
            "within a day",
        ),
        (
            lambda x: bench.trial(x.root, "pearl-a", [0, 1], 10, NOON, 1431),
            "within a day",
        ),
        (lambda x: bench.trial(x.root / "no", "pearl-a", [0], 10, NOON), "no profile"),
    ],
)
def test_what_is_refused_writes_nothing(tmp_path, refused, why):
    fake = {"name": "fake", "coin": None}
    host = Bench(tmp_path, A, OPAL)
    (tmp_path / "opt/wangcoin/profiles/fake").mkdir()
    file = tmp_path / "opt/wangcoin/profiles/fake/profile.json"
    file.write_text(json.dumps(fake))
    with pytest.raises(bench.Refused, match=why):
        refused(host)
    assert not (host.state / "bench.json").exists()


def test_a_plan_that_runs_is_not_replaced(abc):
    blocks = abc.plan()
    with pytest.raises(bench.Refused, match="clear"):
        bench.trial(abc.root, "pearl-a", [0], 10, NOON + 1)
    assert abc.json("bench.json") == blocks


def test_the_market_job_has_to_see_the_end_of_a_trial(abc):
    """Two trials of one profile without a time between them are one run for it."""
    abc.pass_minutes(5)
    bench.trial(abc.root, "pearl-a", [0], 10, abc.world.now + 60)
    abc.pass_minutes(10)
    with pytest.raises(bench.Refused, match="five minutes"):  # however late it is
        bench.trial(abc.root, "pearl-a", [1], 10, abc.world.now + 5000)
    abc.pass_minutes(5)
    bench.trial(abc.root, "pearl-a", [1], 10, abc.world.now)


def test_clear_ends_a_plan(abc):
    first, second, *_ = abc.plan()
    now = second["from"] + 100
    bench.clear(abc.root, now)
    assert abc.json("bench.json") == [first, second | {"to": now}]
    with pytest.raises(bench.Refused, match="five minutes"):
        bench.trial(abc.root, "pearl-a", [0], 10, now + 1)
    bench.clear(abc.root, now + 5)
    abc.world.now = now
    abc.pass_minutes(5)
    bench.trial(abc.root, "pearl-a", [0], 10, abc.world.now)


def test_clear_before_a_plan_has_begun(abc):
    abc.world.now = NOON + 100
    abc.plan()
    bench.clear(abc.root, NOON + 200)
    assert abc.json("bench.json") == []


# --- what was measured


def test_the_first_hour_of_a_block_does_not_count(abc):
    abc.plan(["pearl-a", "pearl-b"], hours=3, rounds=1)
    abc.pass_minutes(7 * 60)
    hours, samples, profiles = bench.read(abc.root, [], 7, abc.world.now)
    assert [profile["name"] for profile in profiles] == ["pearl-a", "pearl-b"]
    for profile, begin in zip(profiles, (NOON, NOON + 3 * HOUR), strict=True):
        rows = bench.measured(profile, hours, samples)
        begins = {row.begin // HOUR - begin // HOUR for row in rows}
        assert begins == {1, 2}
        assert len(rows) == 8


def test_only_benchmark_hours_count(abc):
    abc.world.rates = {"pearl-a": {"hs": HS}}
    abc.pass_minutes(4 * 60)  # as usual
    abc.plan(["pearl-a"], hours=3, rounds=1)
    abc.pass_minutes(5 * 60)
    hours, samples, (profile,) = bench.read(abc.root, [], 7, abc.world.now)
    rows = bench.measured(profile, hours, samples)
    begins = {row.begin for row in rows if row.whole}
    assert min(begins) >= NOON + 5 * HOUR
    assert len(begins) == 3


def test_the_rates_that_come_out_are_those_that_went_in(abc):
    abc.fast = {"pearl-b": 1.1, "pearl-c": 0.9}
    abc.plan()
    abc.pass_minutes(19 * 60)
    hours, samples, profiles = bench.read(abc.root, [], 7, abc.world.now)
    for profile, speed in zip(profiles, (1.0, 1.1, 0.9), strict=True):
        cards = bench.by_card(bench.measured(profile, hours, samples))
        assert list(cards) == [0, 1, 2, 3]
        assert all(t.hs == pytest.approx(speed * HS, rel=1e-3) for t in cards.values())


def test_an_hour_counts_when_the_next_one_is_over(tmp_path):
    """Before that nobody knows whether the card was taken early in the next one."""
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=3, rounds=1)

    def counted() -> int:
        hours, samples, (profile,) = bench.read(tmp_path, [], 7, host.world.now)
        return len(bench.measured(profile, hours, samples)) // 4

    host.pass_minutes(2 * 60 + 10)
    assert counted() == 0
    host.pass_minutes(60)
    assert counted() == 1
    host.pass_minutes(60)
    assert counted() == 2


def test_a_counter_that_begins_from_zero(tmp_path):
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=5, rounds=1)
    host.pass_minutes(3 * 60 + 30)
    host.world.accepted = 0
    host.pass_minutes(3 * 60)
    hours, samples, (profile,) = bench.read(tmp_path, [], 7, host.world.now)
    rows = bench.measured(profile, hours, samples)
    assert {(row.begin - NOON) // HOUR for row in rows} == {1, 2, 4}


def test_a_worker_that_the_pool_counts_from_zero(tmp_path):
    """Its shares would be put down to the other cards."""
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=5, rounds=1)
    host.pass_minutes(3 * 60 + 30)
    host.world.hashes[1] = 0.0
    host.pass_minutes(4 * 60)
    hours, samples, (profile,) = bench.read(tmp_path, [], 7, host.world.now)
    rows = bench.measured(profile, hours, samples)
    assert {(row.begin - NOON) // HOUR for row in rows if row.whole} == {1, 2, 4}


def test_old_figures_of_the_pool(tmp_path):
    """The market job uses them for ten minutes when the pool is silent."""
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=6, rounds=1)
    host.pass_minutes(7 * 60)
    hours, samples, (profile,) = bench.read(tmp_path, [], 7, host.world.now)
    for sample in samples:
        old = sample["time"] == NOON + 3 * HOUR
        sample["coins"]["pearl"]["account_age"] = 300 if old else 2
    rows = bench.measured(profile, hours, samples)
    assert {(row.begin - NOON) // HOUR for row in rows} == {1, 4, 5}


@pytest.mark.parametrize(
    "line",
    [
        {"mining_s": 3500, "idle_s": 100},  # the miner was started again
        {"mining_s": 3300, "used_s": 300},
        {"mining_s": 3560, "used_s": 40},
        {"mining_s": 3590, "held_idle_s": 10},
    ],
)
def test_an_hour_with_a_break_does_not_count(tmp_path, line):
    """Nor does the one before: the break may have been before the pool was asked, some
    minutes after the hour."""
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=6, rounds=1)
    host.pass_minutes(7 * 60)
    for one in host.world.hours:
        if (one["hour"], one["minor"]) == (NOON + 3 * HOUR, 2):
            one |= line
    lines = [json.dumps({"used_s": 0, "held_idle_s": 0} | x) for x in host.world.hours]
    lines = [text[:-1] + ', "temp_max": 60, "throttle_s": 0}' for text in lines]
    (host.state / "hours.jsonl").write_text("\n".join(lines))
    hours, samples, (profile,) = bench.read(tmp_path, [], 7, host.world.now)
    rows = bench.measured(profile, hours, samples)
    seen = {(row.card, (row.begin - NOON) // HOUR) for row in rows if row.whole}
    everything = {(card, number) for card in range(4) for number in range(1, 6)}
    assert everything - seen == {(2, 2), (2, 3)}
    assert bench.by_card(rows)[2].mined == 3 * HOUR


def test_samples_that_are_not_an_hour_apart(tmp_path):
    """The pool's counters are read some minutes after the hour, not always as many."""
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=3, rounds=1)
    host.pass_minutes(60)
    host.pass_minutes(60, step=4)
    host.world.wait(200)  # the next samples come later than the ones before
    host.pass_minutes(120)
    hours, samples, (profile,) = bench.read(host.root, [], 7, host.world.now)
    rows = bench.measured(profile, hours, samples)
    assert len(rows) == 2 * 4
    assert {row.end - row.begin for row in rows} != {HOUR}
    for row in rows:
        assert row.hashes / (row.end - row.begin) == pytest.approx(HS, rel=1e-3)


def test_shares_are_divided_by_work(tmp_path):
    host = Bench(tmp_path, A)
    host.plan(["pearl-a"], hours=2, rounds=1)
    host.weak = {3: 0.5}
    for _ in range(25):
        host.pass_minutes(5)
        host.world.rejected += 1
    host.pass_minutes(55)
    hours, samples, (profile,) = bench.read(host.root, [], 7, host.world.now)
    rows = {row.card: row for row in bench.measured(profile, hours, samples)}
    total = 4 * 12 * round(300 / 80)
    assert {row.counts for row in rows.values()} == {(total, 12)}
    assert sum(row.shares for row in rows.values()) == pytest.approx(total)
    assert rows[3].shares == pytest.approx(total / 7)
    assert f"{12 / (total + 12):.1%} of the shares rejected" in host.report()


def hour(card, hs=HS, shares=100, hours=1.0) -> "bench.Hour":
    end = NOON + hours * HOUR
    hashes = hs * hours * HOUR
    return bench.Hour(card, NOON, end, True, hashes, shares, (shares, 0), 60, 0)


def test_the_error_is_one_over_the_root_of_the_shares():
    tally = bench.Tally([hour(0, shares=60), hour(0, shares=40)])
    assert tally.sd / tally.hs == pytest.approx(0.1)
    hs, error = bench.mean([bench.Tally([hour(n)]) for n in range(4)])
    assert (hs, error) == (pytest.approx(HS), pytest.approx(HS / math.sqrt(400)))


def test_work_without_a_share_says_nothing():
    """The pool's two counters need not change at the same moment."""
    rates = {
        "a": {0: bench.Tally([hour(0, 2 * HS, shares=0)])},
        "b": {0: bench.Tally([hour(0)])},
    }
    assert any("cannot be told apart" in line for line in bench.ranking(rates))


def test_every_card_counts_the_same_however_long_it_mined():
    slow = bench.Tally([hour(0, 100e12, hours=1)])
    fast = bench.Tally([hour(1, 200e12, hours=0.1)])
    assert bench.mean([slow, fast])[0] == pytest.approx(150e12)


def found(**rates) -> dict:
    """Profile -> tallies of four cards with 2500 shares in all, an error of 2%."""
    return {
        name: {n: bench.Tally([hour(n, hs, 625)]) for n in range(4)}
        for name, hs in rates.items()
    }


def test_ranking_says_what_cannot_be_told_apart():
    # twice the combined error is 2 * hypot(2%, 2%) = 5.7%
    text = "\n".join(bench.ranking(found(a=100e12, b=96e12, c=93e12)))
    lines = text.splitlines()
    assert lines[1].startswith("1. a: 100 TH/s +-2.0%")
    assert [line[:4] for line in lines[1:4]] == ["1. a", "2. b", "3. c"]
    assert "a and b cannot be told apart" in text
    assert "b and c cannot be told apart" in text
    assert "a and c" not in text


def test_ranking_uses_only_cards_that_all_have_mined_on():
    rates = found(a=100e12, b=90e12)
    del rates["a"][3]
    rates["b"][3] = bench.Tally([hour(3, 500e12)])
    lines = bench.ranking(rates)
    assert "cards 0, 1, 2:" in lines[0]
    assert lines[1].startswith("1. a")
    rates["b"] = {3: rates["b"][3]}
    assert bench.ranking(rates) == [
        "No ranking: there is no card on which all of them have mined yet."
    ]


def test_nothing_is_compared_with_a_first_one_that_has_not_mined(abc):
    abc.plan(["pearl-b", "pearl-c"], hours=2, rounds=1)
    abc.pass_minutes(6 * 60)
    text = abc.report("pearl-a", "pearl-b", "pearl-c")
    assert "pearl-a\n  no hour counts yet" in text
    assert "% of pearl" not in text and "1. pearl-" in text


def test_a_miner_that_is_credited_nothing(abc):
    abc.fast = {"pearl-b": 0.0}
    abc.plan(["pearl-a", "pearl-b"], hours=2, rounds=1)
    abc.pass_minutes(5 * 60)
    text = abc.report()
    assert "2. pearl-b: 0 TH/s" in text
    assert "told apart" not in text
    with pytest.raises(bench.Refused, match="no share"):
        bench.accept(abc.root, "pearl-b", 7, abc.world.now)


def test_a_miner_whose_shares_are_all_rejected(tmp_path):
    host = Bench(tmp_path, A)
    host.fast = {"pearl-a": 0.0}
    host.plan(["pearl-a"], hours=2, rounds=1)
    for _ in range(36):
        host.pass_minutes(5)
        host.world.rejected += 1
        host.world.accepted = 0
    assert "100.0% of the shares rejected" in host.report()


def test_report(abc):
    abc.fast = {"pearl-b": 0.5}
    abc.temp, abc.throttle_s = 71, 5
    abc.plan(["pearl-a", "pearl-b"], hours=3, rounds=1)
    abc.pass_minutes(7 * 60)
    (abc.root / "logs").mkdir()
    lines = [
        {"time": when, "supplies": {}, "cards": {"0": {"power": watts, "doing": doing}}}
        for when, watts, doing in [
            (NOON + 60, 999, "mining"),  # in the first hour, which does not count
            (NOON + 1.5 * HOUR, 340, "mining"),
            (NOON + 1.6 * HOUR, 344, "mining"),
            (NOON + 1.7 * HOUR, None, "mining"),  # the controller had no sample
            (NOON + 1.8 * HOUR, 25, "waiting"),
        ]
    ]
    log = "\n".join(map(json.dumps, lines)) + '\n{"time": 1'  # still being written
    (abc.root / "logs/power-1.jsonl").write_text(log)
    asked = []

    def own(card, begin, end):
        asked.append((card, begin, end))
        return 128e12 if card == 0 else None

    text = abc.report(own=own)
    first, second = text.split("\n\n")[:2]
    lines = first.splitlines()
    assert lines[0] == "pearl-a"
    assert lines[1].startswith("  card 0: 125 TH/s +-10.")
    assert "100.0% of pearl-a, 2.0 h, about 96 shares" in lines[1]
    assert "the miner's journal says 128 TH/s, 342 W, up to 71 C" in lines[1]
    assert "slowed down for 10 s" in lines[1]
    assert "journal" not in lines[2]
    assert " W" not in lines[2]
    assert "62.5 TH/s" in second
    assert "50.0% of pearl-a" in second
    assert "1. pearl-a: 125 TH/s" in text
    assert all(end - begin == HOUR for _, begin, end in asked)


def test_report_takes_the_named_ones_in_their_order(abc):
    abc.plan(hours=2, rounds=1)
    abc.pass_minutes(8 * 60)
    text = abc.report("pearl-c", "pearl-a")
    assert text.index("pearl-c") < text.index("pearl-a")
    assert "100.0% of pearl-c" in text.split("pearl-a\n")[1]
    assert "pearl-b" not in text
    with pytest.raises(bench.Refused, match="no benchmark ran"):
        abc.report(days=0.01)


def test_report_of_a_trial(tmp_path):
    """No whole hour, but the pool's counters show whether the miner works."""
    host = Bench(tmp_path, A, B, normal=False)
    host.pass_minutes(5)
    for name, card in (("pearl-a", 1), ("pearl-b", 2)):
        bench.trial(host.root, name, [card], 10, host.world.now + 100)
        host.pass_minutes(10)
        host.world.rejected += 1
        host.pass_minutes(50)
    text = host.report("pearl-b")
    assert "no hour counts yet" in text
    assert "accepted 8 shares, rejected 1," in text
    assert text.endswith("credited work to w2\n")


def test_report_of_a_trial_after_a_plan(tmp_path):
    host = Bench(tmp_path, A, normal=False)
    host.plan(["pearl-a"], hours=3, rounds=1)
    host.pass_minutes(5 * 60)
    bench.trial(host.root, "pearl-a", [2], 10, host.world.now + 100)
    host.pass_minutes(15)
    text = host.report()
    assert "accepted 8 shares, rejected 0, and credited work to w2" in text
    assert "2.0 h" in text


def test_the_last_run_right_after_another_one(tmp_path):
    """What the pool credits first can still be the work of the one before."""
    host = Bench(tmp_path, A, B, normal=False)
    host.pass_minutes(5)
    host.plan(["pearl-a", "pearl-b"], hours=2, rounds=1)
    host.pass_minutes(4 * 60)
    assert "last run alone is not known" in host.report("pearl-b")


def test_report_of_a_trial_with_old_figures_of_the_pool(tmp_path):
    host = Bench(tmp_path, A, normal=False)
    host.pass_minutes(5)
    for _ in range(2):
        bench.trial(host.root, "pearl-a", [1], 10, host.world.now + 100)
        host.pass_minutes(20)
    samples = host.world.memory["samples"]
    assert "accepted 8 shares" in bench.last_run(A, samples)
    end = [sample for sample in samples if sample["ran"]["bench"]][-1]
    [begin] = [s for s in samples if s["time"] == end["ran"]["since"]]
    for sample in (begin, end):
        sample["coins"]["pearl"]["account_age"] = 300
        assert "last run alone is not known" in bench.last_run(A, samples)
        del sample["coins"]["pearl"]["account_age"]  # nobody knows
        assert "last run alone is not known" in bench.last_run(A, samples)
        sample["coins"]["pearl"]["account_age"] = 2
    begin["coins"]["pearl"]["hashes"] = {"w2": 1e30}  # one worker began anew
    end["coins"]["pearl"]["hashes"]["w2"] = 100.0
    assert "from zero" in bench.last_run(A, samples)


@pytest.mark.parametrize("what", ["accepted", "rejected", "w1"])
def test_a_counter_that_was_set_back_for_a_moment(what):
    """At the end it can be higher than at the beginning all the same."""

    def sample(when, count):
        seen = {"accepted": when, "rejected": when, "hashes": {"w1": when}}
        (seen["hashes"] if what == "w1" else seen)[what] = count
        return {"time": when, "coins": {"pearl": seen}}

    samples = [sample(n, count) for n, count in enumerate((100, 120, 5, 110))]
    samples.insert(2, {"time": 1, "coins": {}})  # the pool was silent
    assert bench.began_anew("pearl", samples, 0, 3)
    assert not bench.began_anew("pearl", samples, 0, 1)
    assert not bench.began_anew("pearl", samples, 2, 3)


def test_report_of_the_very_first_trial(tmp_path):
    """The pool has never seen the address, and no sample is taken when it begins."""
    host = Bench(tmp_path, A, normal=False)
    host.world.known = False
    host.pass_minutes(80)
    bench.trial(host.root, "pearl-a", [1], 10, host.world.now + 100)
    host.pass_minutes(10)
    host.world.known = True
    host.pass_minutes(5)
    assert "accepted 8 shares, rejected 0," in host.report("pearl-a")
    samples = host.world.memory["samples"]
    samples[0]["ran"]["profile"] = "pearl-b"  # so it is not the first one
    assert "last run alone is not known" in bench.last_run(A, samples)


def test_report_of_a_trial_with_a_sample_an_hour(tmp_path):
    """Nobody can tell what the pool counted during the trial alone."""
    host = Bench(tmp_path, A)
    host.world.rates = {"pearl-a": {"hs": HS}}
    host.pass_minutes(65)
    bench.trial(host.root, "pearl-a", [1], 10, host.world.now + 100)
    host.pass_minutes(30)
    assert "last run alone is not known" in host.report("pearl-a")
    host.pass_minutes(60)
    assert "last run alone is not known" in host.report("pearl-a")


def test_report_of_a_trial_after_the_pool_forgot_us(tmp_path):
    """The other miner's shares since the last sample are not those of the trial."""
    host = Bench(tmp_path, A, B)
    host.world.rates = {"pearl-b": {"hs": HS}}
    host.pass_minutes(55)
    host.world.accepted = -4 * 4  # so that it is zero in the next sample
    host.pass_minutes(55)
    bench.trial(host.root, "pearl-a", [1], 10, host.world.now + 100)
    host.pass_minutes(60)
    assert "last run alone is not known" in host.report("pearl-a")


def test_report_of_a_trial_in_which_the_pool_forgot_us(tmp_path):
    host = Bench(tmp_path, A, normal=False)
    host.pass_minutes(5)
    for _ in range(2):  # from the first one on there is a sample in every run
        bench.trial(host.root, "pearl-a", [1], 10, host.world.now + 100)
        host.world.accepted = 1000
        host.pass_minutes(5)
        host.world.accepted = 0
        host.pass_minutes(15)
    assert "from zero" in host.report("pearl-a")


def test_accept_writes_what_the_market_job_reads(abc):
    abc.fast = {"pearl-b": 1.2}
    (abc.state / "rates.json").write_text('{"pearl-c": {"hs": 1.0}}')
    abc.plan(["pearl-a", "pearl-b"], hours=3, rounds=1)
    abc.pass_minutes(5 * 60)
    with pytest.raises(bench.Refused, match="no hour"):
        bench.accept(abc.root, "pearl-c", 7, abc.world.now)
    abc.pass_minutes(60)
    for name in ("pearl-a", "pearl-b"):
        bench.accept(abc.root, name, 7, abc.world.now)
    rates = abc.json("rates.json")
    assert set(rates) == set(NAMES)
    assert rates["pearl-b"]["hs"] == pytest.approx(1.2 * HS, rel=1e-3)
    assert 0 < rates["pearl-b"]["rel_sd"] < 0.1
    assert rates["pearl-b"]["when"] == abc.world.now
    abc.world.rates = rates
    abc.pass_minutes(60)  # the plan has ended
    assert abc.world.decision["profile"] == "pearl-b"
    assert abc.world.decision["cards"] is None


@pytest.mark.parametrize(
    "said, figure",
    [
        ("GPU0 101.5 MH/s 300 W\nsum 99 mh/s, 1 share\nGPU0 0.1 GH/s\n", 100e6),
        ("\x1b[32m125.3TH/s\x1b[0m\n", 125.3e12),
        ("[GPU0:125 TH/s]\n", 125e12),
        ("125 TH/s, 0.38 TH/s/W\n", 125e12),
        ("no rate here, not even h/s\n", None),
        ("1.2e+02 TH/s, or 1,250 GH/s\n", None),
        ("", None),
    ],
)
def test_what_a_miner_says_of_itself(monkeypatch, said, figure):
    asked = []

    def run(argv, **_):
        asked.append(argv)
        return type("Done", (), {"stdout": said})

    monkeypatch.setattr(bench.subprocess, "run", run)
    found = bench.own_figure(2, NOON, NOON + 60)
    assert found == (figure and pytest.approx(figure))
    assert f"wangcoin-miner@{2}.service" in asked[0]
    assert f"--since=@{NOON}" in asked[0]


def test_the_commands(abc, monkeypatch, capsys):
    monkeypatch.setattr(time, "time", lambda: abc.world.now)
    bench.main(
        ["plan", "pearl-a", "pearl-b", "--hours", "2", "--cards", "1,2"], abc.root
    )
    lines = capsys.readouterr().out.splitlines()
    assert "pearl-a on 1, 2" in lines[0]
    assert "accepted profiles" in lines[-1]
    abc.pass_minutes(9 * 60)
    monkeypatch.setattr(bench, "own_figure", lambda *_: 126e12)
    monkeypatch.setattr(bench, "POWER_LOGS", abc.root / "logs")
    bench.main(["report"], abc.root)
    text = capsys.readouterr().out
    assert "By credited work on cards 1, 2:" in text
    assert "the miner's journal says 126 TH/s" in text
    bench.main(["accept", "pearl-a"], abc.root)
    text = capsys.readouterr().out
    assert "pearl-a: 125 TH/s +-" in text and "the mean of cards 1, 2" in text
    bench.main(["clear"], abc.root)
    abc.pass_minutes(10)
    bench.main(["trial", "pearl-a", "--card", "3"], abc.root)
    assert abc.json("bench.json")[0]["cards"] == [3]
    for more, gap, length in (
        ([], 420, 600),
        (["--apart", "8", "--minutes", "7"], 480, 420),
    ):
        bench.main(["clear"], abc.root)
        abc.pass_minutes(10)
        words = ["trial", "pearl-a", "--card", "3", "--card", "1", *more]
        bench.main(words, abc.root)
        first, second = abc.json("bench.json")
        begin = abc.world.now
        assert [
            (b["profile"], b["cards"], b["from"], b["to"]) for b in (first, second)
        ] == [
            ("pearl-a", [3], begin, begin + gap),
            ("pearl-a", [3, 1], begin + gap, begin + gap + length),
        ]


def test_nothing_is_written_to_a_host_without_wangcoin(tmp_path):
    with pytest.raises(bench.Refused, match="not installed"):
        bench.clear(tmp_path, NOON)
    assert not list(tmp_path.iterdir())
