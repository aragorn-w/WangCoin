"""The log of an attended measurement: which card hangs on which power supply."""

import importlib.util
import itertools
import json
import random
from pathlib import Path

import pytest

FILE = Path(__file__).resolve().parents[1] / "live/power.py"
spec = importlib.util.spec_from_file_location("power", FILE)
power = importlib.util.module_from_spec(spec)
spec.loader.exec_module(power)

NOON = 1_800_000_000 // 3600 * 3600
CARDS = {"0": "left", "1": "right", "2": "right", "3": "left"}  # as they are wired


# --- the sensors


def sensor(root: Path, number: int, driver: str, usb: str, watts) -> Path:
    """One hwmon folder as the kernel shows it: a link into the folder of its device."""
    real = root / f"sys/devices/usb3/{usb}/{usb}:1.0/0003.{number}/hwmon/hwmon{number}"
    real.mkdir(parents=True)
    (real / "name").write_text(f"{driver}\n")
    for n, label in enumerate(("power +12v", "power total"), 1):
        (real / f"power{n}_label").write_text(f"{label}\n")
        (real / f"power{n}_input").write_text(f"{(watts + n - 2) * 1_000_000}\n")
    links = root / "sys/class/hwmon"
    links.mkdir(parents=True, exist_ok=True)
    (links / f"hwmon{number}").symlink_to(real)
    return real / "power2_input"


def host_json(root: Path, **content) -> None:
    (root / "etc/wangcoin").mkdir(parents=True, exist_ok=True)
    (root / "etc/wangcoin/host.json").write_text(json.dumps(content))


def test_without_the_key_the_driver_and_the_usb_path_name_the_supplies(tmp_path):
    sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    sensor(tmp_path, 5, "k10temp", "3-9", 50)
    sensor(tmp_path, 6, "corsairpsu", "3-11", 532)
    assert power.loads(tmp_path) == {"3-2": 138, "3-11": 532}
    host_json(tmp_path, user="somebody")
    assert power.loads(tmp_path) == {"3-2": 138, "3-11": 532}


def test_the_supplies_of_host_json(tmp_path):
    sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    sensor(tmp_path, 6, "corsairpsu", "3-11", 532)
    pattern = f"{tmp_path}/sys/devices/usb3/%s/*/*/hwmon/hwmon*/power2_input"
    supplies = [
        {"name": "left", "sensor": pattern % "3-11"},
        {"name": "right", "sensor": pattern % "3-2"},
    ]
    host_json(tmp_path, supplies=supplies)
    assert power.loads(tmp_path) == {"left": 532, "right": 138}


@pytest.mark.parametrize("bad", ["", "N/A\n", "0\n", "-5000000\n", None])
def test_a_supply_that_cannot_be_read(tmp_path, bad):
    file = sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    sensor(tmp_path, 6, "corsairpsu", "3-11", 532)
    file.unlink() if bad is None else file.write_text(bad)
    assert power.loads(tmp_path) == {"3-2": None, "3-11": 532}


def test_a_supply_that_goes_away_while_it_is_looked_for(tmp_path):
    file = sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    sensor(tmp_path, 6, "corsairpsu", "3-11", 532)
    (file.parent / "name").unlink()
    assert power.loads(tmp_path) == {"3-11": 532}


def test_a_pattern_that_fits_two_files(tmp_path):
    sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    pattern = f"{tmp_path}/sys/devices/usb3/*/*/*/hwmon/hwmon*/power*_input"
    host_json(tmp_path, supplies=[{"name": "left", "sensor": pattern}])
    assert power.loads(tmp_path) == {"left": None}


# --- the controller's samples


def status(root: Path, when: float, **cards) -> None:
    folder = root / "var/lib/wangcoin/state"
    folder.mkdir(parents=True, exist_ok=True)
    cards = {name[1:]: card for name, card in cards.items()}
    text = json.dumps({"time": when, "cards": cards})
    (folder / "status.json").write_text(text)


def test_the_cards_come_from_the_controllers_status(tmp_path):
    card = {"doing": "mining", "why": "benchmark", "idle_s": 700, "profile": "pearl-a"}
    card |= {"power": 351.2, "temp": 71, "throttle": 0}
    status(tmp_path, NOON, c0=card, c2={"doing": "off", "profile": None})
    kept = {k: card[k] for k in ("doing", "profile", "power", "temp", "throttle")}
    nothing = dict.fromkeys(("power", "temp", "throttle"))
    assert power.cards(tmp_path, NOON + 5) == {
        "0": kept,
        "2": {"doing": "off", "profile": None} | nothing,
    }


def test_an_old_status_says_nothing(tmp_path):
    assert power.cards(tmp_path, NOON) == {}
    status(tmp_path, NOON, c0={"doing": "mining"})
    assert power.cards(tmp_path, NOON + 31) == {}
    assert power.cards(tmp_path, NOON - 31) == {}


def test_no_program_is_started():
    text = FILE.read_text()
    assert "subprocess" not in text and "sampler.py" not in text


# --- the log


def ends_after(count):
    """A sleep() that somebody ends with Ctrl-C."""
    naps = itertools.count(1)

    def sleep(seconds):
        assert seconds == 3
        if next(naps) >= count:
            raise KeyboardInterrupt

    return sleep


def test_the_log(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(power.time, "time", lambda: NOON)
    sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    file = sensor(tmp_path, 6, "corsairpsu", "3-11", 532)
    file.write_text("")
    card = {"doing": "mining", "power": 351.2, "temp": 71, "throttle": 0x20}
    status(tmp_path, NOON, c0=card, c1={"doing": "used"})
    made = power.log(tmp_path, tmp_path / "logs", 3, ends_after(2))
    assert made.parent == tmp_path / "logs" and made.match("power-*.jsonl")
    lines = [json.loads(text) for text in made.read_text().splitlines()]
    assert len(lines) == 2
    assert lines[0]["time"] == NOON
    assert lines[0]["supplies"] == {"3-2": 138, "3-11": None}
    assert lines[0]["cards"] == power.cards(tmp_path, NOON)
    shown = capsys.readouterr().out.splitlines()
    assert "3-2 138 W  3-11 ?" in shown[0]
    assert "card 0 351 W 71 C slowed down" in shown[0]
    assert "card 1 ?" in shown[0]


def test_a_log_without_the_controller_says_so(tmp_path, capsys):
    sensor(tmp_path, 4, "corsairpsu", "3-2", 138)
    made = power.log(tmp_path, tmp_path / "logs", 3, ends_after(1))
    assert json.loads(made.read_text())["cards"] == {}
    assert "no answer from the controller" in capsys.readouterr().out


def test_no_log_without_a_power_supply(tmp_path):
    with pytest.raises(power.Refused, match="no power supply"):
        power.log(tmp_path, tmp_path / "logs", 3, ends_after(1))
    assert not (tmp_path / "logs").exists()


# --- which card hangs on which supply


class Host:
    """Two supplies with 140 W each besides the cards, a reading every 3 seconds."""

    def __init__(self, noise=8.0, slot=0.15):
        self.now, self.lines = NOON, []
        self.random = random.Random(1)
        self.noise = noise
        self.slot = slot  # the part that a card gets through the board, from `left`
        self.draws = dict.fromkeys(CARDS, 25.0)
        self.base = {"left": 140.0, "right": 140.0}
        self.wires = dict(CARDS)

    def wait(self, seconds: int, **draws) -> "Host":
        self.draws |= {name[1:]: watts for name, watts in draws.items()}
        for _ in range(seconds // 3):
            loads = dict(self.base)
            for card, watts in self.draws.items():
                loads["left"] += self.slot * watts
                loads[self.wires[card]] += (1 - self.slot) * watts
            spread = self.random.uniform
            for name in loads:
                loads[name] += spread(-self.noise, self.noise)
            cards = {
                card: {"power": watts + spread(-3, 3), "temp": 60, "throttle": 0}
                for card, watts in self.draws.items()
            }
            line = {"time": self.now, "supplies": loads, "cards": cards}
            self.lines.append(line)
            self.now += 3
        return self

    def verdicts(self) -> dict[str, str | None]:
        return {card: power.supply_of(self.steps(card))[0] for card in CARDS}

    def steps(self, card: str) -> list:
        return [step for step in power.steps(self.lines) if step.card == card]


def test_one_card_at_a_time():
    host = Host().wait(90)
    for card in CARDS:  # they stay on, as when four cards begin one after the other
        host.wait(90, **{f"c{card}": 350.0})
    assert host.verdicts() == CARDS
    (step,) = host.steps("1")
    assert step.own == pytest.approx(325, abs=5)
    assert step.loads["right"] == pytest.approx(0.85 * 325, abs=12)
    assert step.loads["left"] == pytest.approx(0.15 * 325, abs=12)


def test_a_stop_says_as_much_as_a_start():
    host = Host().wait(90, c1=350.0).wait(90, c1=25.0)
    (step,) = host.steps("1")
    assert step.own == pytest.approx(-325, abs=5)
    assert host.verdicts() == {"0": None, "1": "right", "2": None, "3": None}


def test_a_sample_of_the_controller_can_be_half_a_minute_old():
    """After the last miner has ended it looks at the cards less often."""
    host = Host().wait(90, c1=350.0).wait(90, c1=25.0)
    for line in host.lines[30:42]:  # 30 s and two of its rounds
        line["cards"]["1"]["power"] = 350.0
    (step,) = host.steps("1")
    assert step.loads["right"] == pytest.approx(0.85 * -325, abs=12)
    assert host.verdicts()["1"] == "right"


def test_up_and_down_and_up_is_one_step():
    """All three would be measured with the same readings."""
    host = Host().wait(90).wait(3, c1=350.0).wait(3, c1=25.0).wait(90, c1=350.0)
    (step,) = host.steps("1")
    assert step.own > 0 and host.verdicts()["1"] == "right"
    assert "by one step only" in "\n".join(power.which(host.lines))


def test_two_steps_are_enough():
    host = Host().wait(90).wait(90, c1=350.0).wait(90, c1=25.0)
    assert "card 1: on right" in power.which(host.lines)


def test_a_miner_that_begins_slowly():
    host = Host().wait(90).wait(45, c0=150.0).wait(90, c0=350.0)
    assert len(host.steps("0")) == 1
    assert host.verdicts()["0"] == "left"


def test_a_short_test_of_the_card_is_no_step():
    assert Host().wait(90).wait(9, c0=300.0).wait(90, c0=25.0).steps("0") == []


def test_a_step_that_the_slot_alone_could_explain():
    """75 W through the slot from one supply, 30 W through its cable from the other."""
    host = Host(noise=0, slot=75 / 105).wait(90, c1=95.0).wait(90, c1=200.0)
    assert host.steps("1") == [] and host.verdicts()["1"] is None


def test_two_cards_at_once_are_not_clear():
    host = Host().wait(90).wait(6, c0=350.0).wait(90, c1=350.0)
    assert host.verdicts()["0"] is host.verdicts()["1"] is None
    assert "card 1 +3" in host.steps("0")[0].why


def test_small_changes_of_other_cards_add_up():
    host = Host(noise=0).wait(90).wait(90, c1=350.0, c0=65.0, c2=65.0, c3=25.0)
    assert "other cards changed" in host.steps("1")[0].why
    assert Host().wait(90).wait(90, c1=350.0, c0=55.0).verdicts()["1"] == "right"


def test_another_card_that_goes_on_mining_does_not_matter():
    host = Host().wait(90, c3=350.0).wait(90, c3=335.0, c1=350.0)
    assert host.verdicts()["1"] == "right"


@pytest.mark.parametrize("supply, other", [("left", 200.0), ("right", -150.0)])
def test_something_else_that_changes_makes_it_unclear(supply, other):
    host = Host().wait(90)
    host.base[supply] += other
    host.wait(90, c1=350.0)
    assert host.verdicts()["1"] is None
    assert "something else" in host.steps("1")[0].why


def test_a_load_that_moves_to_the_other_supply():
    """The sum fits, but the two parts do not come from the card alone."""
    host = Host().wait(90)
    host.base["left"] -= 120
    host.base["right"] += 120
    host.wait(90, c1=350.0)
    assert host.verdicts()["1"] is None


def test_a_card_that_nobody_has_seen():
    host = Host().wait(90).wait(90, c1=350.0)
    for line in host.lines:
        line["cards"]["3"]["power"] = None
    assert host.verdicts()["1"] is None
    assert "nobody knows what the other cards did" in host.steps("1")[0].why


def test_a_card_on_both_supplies():
    host = Host(slot=0.4).wait(90).wait(90, c1=350.0)
    assert host.verdicts()["1"] is None
    assert "both" in host.steps("1")[0].why


def test_steps_that_do_not_agree():
    host = Host().wait(90).wait(90, c1=350.0).wait(90, c1=25.0)
    host.wires["1"] = "left"
    host.wait(90, c1=350.0)
    supply, why = power.supply_of(host.steps("1"))
    assert supply is None and "do not agree" in why


def test_an_unclear_step_does_not_spoil_a_clear_one():
    host = Host().wait(90, c1=350.0)
    host.base["left"] += 300
    host.wait(90, c1=25.0).wait(90, c1=350.0)
    assert [step.why is None for step in host.steps("1")] == [False, True]
    assert host.verdicts()["1"] == "right"


def test_a_log_that_ends_too_soon():
    host = Host().wait(90).wait(18, c1=350.0)
    assert host.verdicts()["1"] is None
    assert "too few readings" in host.steps("1")[0].why


def test_a_supply_that_was_silent():
    host = Host().wait(90).wait(90, c1=350.0)
    for line in host.lines[-28:]:
        line["supplies"]["left"] = None
    assert host.verdicts()["1"] is None
    assert "too few readings" in host.steps("1")[0].why


def test_only_one_supply_is_known():
    """The other one may feed the card."""
    host = Host().wait(90).wait(90, c1=350.0)
    for line in host.lines:
        del line["supplies"]["left"]
    with pytest.raises(power.Refused, match="only one power supply"):
        power.which(host.lines)


def test_what_is_said(tmp_path, capsys):
    host = Host().wait(90).wait(90, c1=350.0).wait(6, c0=350.0).wait(90, c3=350.0)
    file = tmp_path / "power-2.jsonl"
    (tmp_path / "power-1.jsonl").write_text("")
    file.write_text("\n".join(map(json.dumps, host.lines)) + '\n{"time": 3')
    power.main(["cards"], tmp_path, tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("card 0: not clear")
    assert "not counted: other cards changed" in lines[1] and "card 3 +3" in lines[1]
    assert lines[2].startswith("card 1: on right, by one step only")
    assert "card +32" in lines[3] and "right +2" in lines[3]
    assert "card 2: not clear: no usable start or stop" in lines[4]
    power.main(["cards", str(file)], tmp_path, tmp_path)
    assert capsys.readouterr().out.splitlines() == lines


def test_cards_whose_power_is_not_known(tmp_path, capsys):
    host = Host().wait(90).wait(90, c1=350.0)
    for line in host.lines:
        line["cards"]["0"]["power"] = None
    assert power.which(host.lines)[0] == (
        "card 0: not clear: the controller did not say what it draws"
    )
    for line in host.lines:
        line["cards"] = {}
    (tmp_path / "power-1.jsonl").write_text("\n".join(map(json.dumps, host.lines)))
    with pytest.raises(power.Refused, match="nothing about the cards"):
        power.main(["cards"], tmp_path, tmp_path)
    power.main(["highest"], tmp_path, tmp_path)  # the supplies are still in it
    assert "left: " in capsys.readouterr().out


def test_a_supply_that_goes_away_during_the_log():
    host = Host().wait(90).wait(180, c1=350.0)
    for line in host.lines[-30:]:
        del line["supplies"]["right"]
    assert host.verdicts()["1"] == "right"
    assert any(text.startswith("right: ") for text in power.highest(host.lines))


# --- the highest values


def test_the_highest_values(tmp_path, capsys):
    host = Host(noise=0).wait(6)
    for line, (watts, temp, throttle) in zip(
        host.lines, [(812.4, 70, 0), (None, 74, 0x20)], strict=True
    ):
        line["supplies"]["left"] = watts
        line["cards"]["0"] |= {"power": 351.0, "temp": temp, "throttle": throttle}
        line["cards"]["1"] = dict.fromkeys(("power", "temp", "throttle"))
    (tmp_path / "power-1.jsonl").write_text("\n".join(map(json.dumps, host.lines)))
    power.main(["highest"], tmp_path, tmp_path)
    text = capsys.readouterr().out
    assert "left: 812 W at " in text and "1 of 2 readings failed" in text
    assert "right: 182 W at " in text and "0 of 2 readings failed" in text
    assert "card 0: 74 C at " in text and "up to 351 W" in text
    assert "slowed down in 1 of 2 readings" in text
    assert "card 1: nothing is known" in text


def test_there_has_to_be_a_log(tmp_path):
    with pytest.raises(power.Refused, match="no log"):
        power.main(["highest"], tmp_path, tmp_path)
    (tmp_path / "power-1.jsonl").write_text('{"time": 1')
    with pytest.raises(power.Refused, match="no log"):
        power.main(["cards"], tmp_path, tmp_path)
