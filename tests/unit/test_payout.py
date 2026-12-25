"""Times are seconds, amounts are coins. T, the pool's payout threshold, is 5."""

import json
from dataclasses import asdict

import pytest

from wangcoin.payout import (
    First,
    checks,
    first_payout,
    flush_ok,
    low_threshold,
    may_mine,
    unconfirmed,
    valid_address,
    warnings,
)
from wangcoin.sources import Account, Payment

T = 5.0
NOW = 1_800_000_000.0
HOUR = 3600
DAY = 24 * HOUR
PAYOUT = Payment("aa11", NOW - 60, 5.1)
SECOND = Payment("bb22", NOW - 30, 5.2)


def account(credited=0.0, pending=0.0, *payments) -> Account:
    return Account(T, credited, pending, 0, 0, {}, list(payments))


def step(f, a=None, arrived=None, now=NOW, age=0.0):
    return first_payout(f, a, T, arrived or {}, now, age)


# --- the first payout


@pytest.mark.parametrize(
    ("pending", "state", "mining"),
    [(2.9, "mining", True), (3.0, "waiting", False), (9.0, "waiting", False)],
)
def test_mining_stops_at_1_2_thresholds(pending, state, mining):
    f, alerts = step(First(), account(3.0, pending))
    assert (f.state, may_mine(f), alerts) == (state, mining, [])
    assert f == First(state, NOW if state == "waiting" else 0.0, seen=True)


@pytest.mark.parametrize("state", ["mining", "waiting"])
def test_a_payment_is_kept_for_confirmation_at_once(state):
    f, alerts = step(First(state, NOW - HOUR), account(0.2, 0.1, PAYOUT))
    assert (f.state, f.txid, f.since, alerts) == ("confirming", "aa11", NOW, [])
    assert not may_mine(f)


def test_a_payment_counts_however_old_the_answer_is():
    f, _ = step(First(), account(0.2, 0.1, PAYOUT), age=1801)
    assert (f.state, f.txid) == ("confirming", "aa11")


def test_two_payouts_in_one_answer():
    f, alerts = step(First(), account(0, 0, SECOND, PAYOUT))
    assert (f.state, f.txid, len(alerts)) == ("confirming", "aa11", 1)
    f, alerts = step(f, account(0, 0, SECOND, PAYOUT))
    assert (f.state, alerts) == ("confirming", [])


def test_the_pause_starts_at_exactly_1_2_thresholds():
    f, _ = first_payout(First(), account(0, 6.18), 5.15, {}, NOW, 0)
    assert f.state == "waiting"  # 1.2 * 5.15 is a little more than 6.18 in floats
    f, _ = first_payout(First(), account(0, 6.17999999), 5.15, {}, NOW, 0)
    assert f.state == "mining"


@pytest.mark.parametrize("a", [account(3.0, 3.0), account(3.0, 1.0), None])
@pytest.mark.parametrize("age", [1801, float("inf"), -1801])
def test_an_old_answer_pauses_mining_and_changes_nothing_else(a, age):
    before = First("mining", NOW - DAY)
    f, alerts = step(before, a, age=age)
    assert (f.state, f.since, alerts) == ("mining", before.since, [])
    assert not may_mine(f)
    f, _ = step(f, account(3.0, 1.0), age=1800)
    assert (f.state, f.since) == ("mining", before.since)
    assert may_mine(f)


def test_an_address_the_pool_does_not_know_yet_may_mine():
    f, alerts = step(First(), None)
    assert f == First()
    assert may_mine(f)
    assert alerts == []


def test_an_address_the_pool_no_longer_knows_may_not():
    f, _ = step(First(), account(3.0, 1.0))
    for _ in range(3):
        f, _ = step(f, None)
        assert f.state == "mining"
        assert not may_mine(f)
    f, _ = step(f, account(3.0, 1.0))
    assert may_mine(f)


def test_an_old_answer_too_shows_that_the_pool_knew_the_address():
    f, _ = step(First(), account(3.0, 1.0), age=1801)
    f, _ = step(f, None)
    assert not may_mine(f)


def test_waiting_ends_when_the_pending_reward_vanishes():
    f, alerts = step(First("waiting", NOW - DAY), account(4.9, 0))
    assert (f.state, f.since, alerts) == ("mining", NOW, [])
    assert may_mine(f)
    f, _ = step(f, None)  # it still knows that the pool knew the address
    assert not may_mine(f)


@pytest.mark.parametrize(
    ("a", "age"),
    [
        (account(4.9, 0.1), 0),
        (account(5.0, 0), 0),
        (account(4.9, 0), 1801),
        (None, 0),
    ],
)
def test_waiting_goes_on(a, age):
    before = First("waiting", NOW - DAY, seen=True)
    f, alerts = step(before, a, age=age)
    assert (f.state, f.since, alerts) == ("waiting", before.since, [])
    assert not may_mine(f)


@pytest.mark.parametrize("age", [0, 4 * DAY])  # the pool may be what does not answer
def test_waiting_for_three_days_alerts_once(age):
    f = First("waiting", NOW, seen=True)
    f, alerts = step(f, account(5, 1), now=NOW + 3 * DAY - 1, age=age)
    assert alerts == []
    f, alerts = step(f, account(5, 1), now=NOW + 3 * DAY, age=age)
    assert len(alerts) == 1
    for days in (3.1, 4, 9):
        f, alerts = step(f, account(5, 1), now=NOW + days * DAY, age=age)
        assert (f.state, alerts) == ("waiting", [])


def test_another_wait_of_three_days_alerts_again():
    f, _ = step(First("waiting", NOW, seen=True), account(5, 1), now=NOW + 3 * DAY)
    f, _ = step(f, account(4, 0), now=NOW + 4 * DAY)
    f, _ = step(f, account(5, 1), now=NOW + 5 * DAY)
    f, alerts = step(f, account(5, 1), now=NOW + 8 * DAY)
    assert (f.state, len(alerts)) == ("waiting", 1)


@pytest.mark.parametrize("status", ["success", "settled"])
def test_an_arrived_payout_ends_it(status):
    before = First("confirming", NOW - HOUR, "aa11")
    f, alerts = step(before, account(0, 0, PAYOUT), {"aa11": (5.1, status)})
    assert (f.state, f.since, f.txid, alerts) == ("normal", NOW, "aa11", [])
    assert may_mine(f)


@pytest.mark.parametrize(
    "arrived",
    [{}]
    + [{"aa11": (5.1, status)} for status in ("initial", "pending", "failure")]
    + [{"bb22": (5.1, "success")}],
)
def test_a_payout_that_does_not_arrive_alerts_once_and_pauses(arrived):
    f = First("confirming", NOW, "aa11")
    f, alerts = step(f, account(0, 0, PAYOUT), arrived, NOW + DAY - 1)
    assert (f.state, alerts) == ("confirming", [])
    f, alerts = step(f, account(0, 0, PAYOUT), arrived, NOW + DAY)
    assert (f.state, len(alerts)) == ("confirming", 1)
    f, alerts = step(f, account(0, 0, PAYOUT), arrived, NOW + 5 * DAY)
    assert (f.state, alerts) == ("confirming", [])
    assert not may_mine(f)
    f, _ = step(f, None, {"aa11": (5.1, "success")}, NOW + 6 * DAY, age=DAY)
    assert f.state == "normal"  # without anybody doing anything
    assert may_mine(f)


@pytest.mark.parametrize("state", ["waiting", "confirming"])
def test_a_clock_that_was_set_back_does_not_silence_the_alert(state):
    f, alerts = step(First(state, NOW + 5 * DAY, "aa11"), account(5, 1))
    assert (f.state, len(alerts)) == (state, 1)


def test_each_further_payout_before_the_first_arrived_alerts_once():
    f = First("confirming", NOW, "aa11")
    second, third = (Payment("b2" * 31 + end, NOW, 5.2) for end in ("01", "02"))
    said = []
    for payments in (
        [PAYOUT],
        [PAYOUT, second, second],
        [second, PAYOUT],
        [PAYOUT, third],  # the pool has corrected its list
        [PAYOUT, second, third],
    ):
        f, alerts = step(f, account(0, 0, *payments))
        said.append(alerts)
    assert [len(alerts) for alerts in said] == [0, 1, 0, 1, 0]
    assert "5.2 coins" in said[1][0]
    assert "b2b2" not in str(said)  # the pool's own text stays out of messages
    assert (f.state, f.txid) == ("confirming", "aa11")


def test_two_further_payouts_of_one_amount_are_two_alerts():
    f = First("confirming", NOW, "aa11")
    a = account(0, 0, PAYOUT, SECOND, Payment("cc33", NOW, SECOND.amount))
    f, alerts = step(f, a)
    assert len(alerts) == 2
    f, alerts = step(f, a)
    assert alerts == []


@pytest.mark.parametrize("age", [0, 1801])
def test_a_second_payout_seen_when_the_first_arrives_alerts_too(age):
    f, a = First("confirming", NOW, "aa11"), account(0, 0, PAYOUT, SECOND)
    f, alerts = step(f, a, {"aa11": (5.1, "success")}, age=age)
    assert (f.state, len(alerts)) == ("normal", 1)


def test_normal_stays_normal():
    f = First("normal", NOW - DAY, "aa11")
    for a, age in (
        (account(9, 9, PAYOUT, SECOND), 0),
        (None, 0),
        (None, float("inf")),
    ):
        assert step(f, a, age=age) == (f, [])
    assert may_mine(f)


def test_a_restart_changes_nothing():
    f, _ = step(First(), account(3.0, 3.0))
    f, _ = step(f, account(3.0, 3.0), now=NOW + 3 * DAY)  # has alerted
    assert First(**json.loads(json.dumps(asdict(f)))) == f


def test_a_payout_made_while_nothing_ran_is_found():
    f = First(**json.loads(json.dumps(asdict(First("waiting", NOW - 5 * DAY)))))
    arrived = {"aa11": (5.1, "success")}
    f, _ = step(f, account(0.3, 0, PAYOUT), arrived)
    assert (f.state, f.txid) == ("confirming", "aa11")
    f, _ = step(f, account(0.3, 0, PAYOUT), arrived)
    assert (f.state, f.txid) == ("normal", "aa11")


# --- the address


CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
PROGRAM = bytes(range(32))


def encoded(prefix, version, program, constant=0x2BC830A3, padding=0) -> str:
    """Any address, also a wrong one. BIP 350's own example is checked below."""
    bits = "".join(f"{byte:08b}" for byte in program)
    if len(bits) % 5:
        bits += f"{padding:0{-len(bits) % 5}b}"
    data = [version] + [int(bits[i : i + 5], 2) for i in range(0, len(bits), 5)]
    head = [ord(c) >> 5 for c in prefix] + [0] + [ord(c) & 31 for c in prefix]
    value = 1
    for digit in head + data + [0] * 6:
        value = value << 5 | digit
        carry = value >> 30
        value &= (1 << 30) - 1
        for i, factor in enumerate(
            (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
        ):
            value ^= factor if carry >> i & 1 else 0
    value ^= constant
    data += [value >> 5 * (5 - i) & 31 for i in range(6)]
    return prefix + "1" + "".join(CHARSET[digit] for digit in data)


GOOD = encoded("prl", 1, PROGRAM)


def test_a_made_up_address_is_valid():
    assert valid_address(GOOD, "prl")


def test_the_published_example_is_valid():  # BIP 350, test vectors
    example = "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0"
    assert valid_address(example, "bc")
    assert not valid_address(example[:-6] + "h2y7hd", "bc")  # checksum of Bech32


def test_every_changed_letter_is_noticed():
    for i in range(len(GOOD)):
        for letter in CHARSET + "1b":
            changed = GOOD[:i] + letter + GOOD[i + 1 :]
            assert valid_address(changed, "prl") == (changed == GOOD)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "prl1",
        encoded("tprl", 1, PROGRAM),
        encoded("prl1", 1, PROGRAM),
        encoded("prl", 0, PROGRAM),
        encoded("prl", 0, PROGRAM, constant=1),
        encoded("prl", 2, PROGRAM),
        encoded("prl", 1, PROGRAM, constant=1),
        encoded("prl", 1, PROGRAM[:20]),
        encoded("prl", 1, PROGRAM + b"\0"),
        encoded("prl", 1, PROGRAM, padding=1),
        encoded("prl", 1, PROGRAM, padding=8),
        GOOD.upper(),
        "PRL" + GOOD[3:],
        GOOD[:-1] + GOOD[-1].upper(),
        GOOD + "\n",
        " " + GOOD,
        GOOD[:-1] + "\u0661",
    ],
)
def test_other_addresses_are_not(address):
    assert not valid_address(address, "prl")


def test_the_same_address_with_another_prefix_is_not():
    assert not valid_address(GOOD, "tprl")
    assert not valid_address(GOOD, "")


# --- the checks before mining


ADDRESS = "prl1testaddress"
RECORD = {
    "coin": "Pearl",
    "address": ADDRESS,
    "checksum_ok": True,
    "deposit_page_network": "Pearl",
    "deposit_page_memo": "none shown",
    "deposit_page_minimum": 3,
    "deposit_page_checked": "2026-12-21",
    "accepts_mining_payouts": True,
}


def reasons(record=RECORD, network="Pearl", **changed) -> list[str]:
    facts = {
        "threshold": 5.0,
        "minimum": 3.0,
        "address_ok": True,
        "threshold_age": 0.0,
        "minimum_age": 0.0,
        "payout_fee": 0.0,
    } | changed
    return checks(record, network, **facts)


def test_a_good_record_and_good_answers_give_no_reason():
    assert reasons() == []


@pytest.mark.parametrize(
    ("changed", "count"),
    [
        ({"threshold": 4.9}, 1),  # below 5
        ({"threshold": 6.0, "minimum": 4.0}, 0),
        ({"threshold": 5.9, "minimum": 4.0}, 1),  # below 1.5 times the minimum
        ({"threshold": 5.0, "minimum": 4.0}, 1),
        ({"threshold": None}, 1),
        ({"threshold_age": DAY - 1}, 0),
        ({"threshold_age": DAY}, 1),
        ({"threshold_age": -DAY}, 1),  # the clock was set back
        ({"minimum": None}, 1),
        ({"minimum_age": 7 * DAY - 1}, 0),
        ({"minimum_age": 7 * DAY}, 1),
        ({"minimum_age": -7 * DAY}, 1),
        ({"address_ok": False}, 1),
        ({"address_ok": None}, 1),
        ({"payout_fee": 2.0}, 0),  # 3 arrive
        ({"payout_fee": 2.1}, 1),
        ({"payout_fee": None}, 1),
        ({"payouts_on": False}, 1),
    ],
)
def test_answers(changed, count):
    found = reasons(**changed)
    assert len(found) == count
    assert ADDRESS not in "".join(found)


def test_not_knowing_about_the_address_is_not_called_a_no():
    assert reasons(address_ok=None) != reasons(address_ok=False)


def test_the_exchange_may_take_a_fee_too():
    record = RECORD | {"deposit_page_fee": 1}
    assert reasons(record, payout_fee=1.0) == []
    assert len(reasons(record, payout_fee=1.5)) == 1


def test_other_coins_have_no_least_threshold_of_five():
    record = RECORD | {"deposit_page_network": "Other", "deposit_page_minimum": 0.1}
    other = {"network": "Other", "minimum": 0.1}
    assert reasons(record, threshold=0.15, **other) == []
    assert len(reasons(record, threshold=0.14999999, **other)) == 1


def test_the_minimum_of_the_deposit_page_counts_if_it_is_higher():
    assert len(reasons(RECORD | {"deposit_page_minimum": 4})) == 1
    assert len(reasons(RECORD | {"deposit_page_minimum": 1}, minimum=4.0)) == 1


MISSING = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("deposit_page_network", MISSING),
        ("deposit_page_network", "Ethereum"),
        ("deposit_page_memo", MISSING),
        ("deposit_page_memo", ""),
        ("deposit_page_memo", "123456"),
        ("checksum_ok", MISSING),
        ("checksum_ok", False),
        ("deposit_page_minimum", MISSING),
        ("deposit_page_minimum", None),
        ("deposit_page_minimum", "3"),
        ("deposit_page_minimum", True),
        ("deposit_page_minimum", -1),
        ("deposit_page_minimum", float("nan")),
        ("deposit_page_minimum", float("inf")),
        ("deposit_page_checked", MISSING),
        ("deposit_page_checked", ""),
        ("deposit_page_fee", None),
        ("deposit_page_fee", -1),
        ("deposit_page_fee", float("nan")),
        ("accepts_mining_payouts", MISSING),
        ("accepts_mining_payouts", False),
    ],
)
def test_one_wrong_field_of_the_record_is_one_reason(field, value):
    record = {k: v for k, v in RECORD.items() if k != field}
    if value is not MISSING:
        record[field] = value
    (reason,) = reasons(record)
    assert field in reason
    assert ADDRESS not in reason
    assert "123456" not in reason


def test_a_lowered_threshold_stops_mining_until_it_is_back():
    assert reasons(threshold=1.0)
    assert reasons(threshold=5.0) == []


# --- a threshold below the least one, by the balance at the pool


NAN, INF = float("nan"), float("inf")
LOW = "the payout threshold is 1, below 5"


@pytest.mark.parametrize(
    ("balance", "low"),
    [
        (0.0, "early"),
        (0.12499999, "early"),
        (0.125, "stop"),  # an eighth of the threshold
        (0.9, "stop"),
        (1.0, "stop"),  # the threshold
        (5.0, "stop"),  # the least one
        (None, "stop"),
        (NAN, "stop"),
        (INF, "stop"),
    ],
)
def test_a_low_threshold_lets_mine_below_an_eighth_of_it(balance, low):
    assert low_threshold(1.0, 5.0, balance) == low


@pytest.mark.parametrize("balance", [0.0, 0.25, 1.0, 5.0, 9.0, None, NAN, INF])
def test_a_threshold_not_below_the_least_one_is_fine_whatever_the_balance(balance):
    assert low_threshold(5.0, 5.0, balance) == "fine"
    assert low_threshold(INF, 5.0, balance) == "fine"
    assert low_threshold(5.55, 1.5 * 3.7, balance) == "fine"  # 5.550000000000001


@pytest.mark.parametrize(
    ("threshold", "low"),
    [
        (5.0, "fine"),
        (4.99999999, "early"),
        (1.0, "early"),
        (0.0, "stop"),  # nothing is below an eighth of it
        (-1.0, "stop"),
        (NAN, "stop"),
        (-INF, "stop"),
    ],
)
def test_the_threshold_with_nothing_at_the_pool(threshold, low):
    assert low_threshold(threshold, 5.0, 0.0) == low


def test_an_eighth_in_floats_is_an_eighth():
    assert low_threshold(1.1, 5.0, 0.018 + 0.1195) == "stop"  # 0.13749999999999998
    assert low_threshold(1.1, 5.0, 0.13749999) == "early"


@pytest.mark.parametrize(
    ("balance", "found"),
    [
        (0.0, []),
        (0.12499999, []),
        (0.125, [LOW]),
        (1.0, [LOW]),
        (5.0, [LOW]),
        (None, [LOW]),
        (NAN, [LOW]),
        (INF, [LOW]),
    ],
)
def test_a_low_threshold_is_a_reason_from_an_eighth_of_it_on(balance, found):
    assert reasons(threshold=1.0, balance=balance) == found


@pytest.mark.parametrize("balance", [0.0, 0.25, 5.0, None, NAN, INF])
def test_a_threshold_that_is_fine_is_judged_as_before(balance):
    assert reasons(balance=balance) == []
    after = "after fees a payout is below the exchange's minimum"
    assert reasons(payout_fee=2.1, balance=balance) == [after]


def test_fees_count_only_for_a_threshold_that_is_fine():
    assert reasons(threshold=1.0, payout_fee=2.1, balance=0.0) == []
    assert reasons(threshold=1.0, payout_fee=2.1, balance=0.25) == [LOW]


def test_the_eighth_is_one_of_the_threshold_not_of_the_least_one():
    record = RECORD | {"deposit_page_minimum": 4}  # the least threshold is 6
    assert reasons(record, threshold=5.0, balance=0.62499999) == []
    assert reasons(record, threshold=5.0, balance=0.625) == [
        "the payout threshold is 5, below 6"
    ]


@pytest.mark.parametrize(
    "changed",
    [
        {"threshold_age": DAY},
        {"minimum": None},
        {"minimum_age": 7 * DAY},
        {"address_ok": False},
        {"address_ok": None},
        {"payout_fee": None},
        {"payouts_on": False},
    ],
)
def test_a_low_threshold_early_on_hides_no_other_reason(changed):
    assert len(reasons(threshold=1.0, balance=0.0, **changed)) == 1


def test_a_threshold_not_read_is_a_reason_whatever_the_balance():
    (reason,) = reasons(threshold=None, balance=0.0)
    assert reason == "the pool's payout threshold was not read for 24 hours"


@pytest.mark.parametrize(
    ("days", "count"), [(0, 0), (2.9, 0), (3, 1), (6, 1), (float("inf"), 1), (-3, 1)]
)
def test_an_unread_minimum_is_worth_a_warning_before_it_stops_mining(days, count):
    assert len(warnings(days * DAY)) == count


# --- later payouts, and what is left at the pool


def test_payouts_that_did_not_arrive_within_a_day():
    def missing(hours, arrived, **more):
        payment = Payment("aa11", NOW - hours * HOUR, 5.1)
        return unconfirmed([payment], arrived, NOW, **more) == [payment]

    assert not missing(23, {})
    assert missing(25, {})
    assert missing(25, {"bb22": (5.1, "success")})
    assert not missing(25, {"aa11": (5.1, "success")})
    assert not missing(25, {"aa11": (5.1, "settled")})
    assert missing(25, {"aa11": (5.1, "pending")})
    assert missing(25, {"aa11": (5.1, "failure")})
    assert missing(25, {"aa11": (5.0, "success")})
    assert missing(25, {"aa11": (5.2, "success")})
    assert missing(-25, {})  # the clock was set back
    # up to the fees may be missing
    assert not missing(25, {"aa11": (5.0, "success")}, fees=0.1)
    assert not missing(25, {"aa11": (5.1, "success")}, fees=0.1)
    assert missing(25, {"aa11": (4.9, "success")}, fees=0.1)
    assert missing(25, {"aa11": (5.2, "success")}, fees=0.1)


def test_the_exchange_books_fewer_decimals_than_the_pool():
    payment = Payment("aa11", NOW - 2 * DAY, 5.10345678)
    for amount, good in ((5.103456, 1), (5.103457, 1), (5.1034, 0), (5.1035, 0)):
        arrived = {"aa11": (amount, "success")}
        assert unconfirmed([payment], arrived, NOW) == ([] if good else [payment])
    for amount, good in ((5.003456, 1), (5.0034, 0)):  # after a fee of 0.1
        arrived = {"aa11": (amount, "success")}
        missing = unconfirmed([payment], arrived, NOW, fees=0.1)
        assert missing == ([] if good else [payment])


def test_only_the_payouts_that_did_not_arrive_are_named():
    old = [Payment(name, NOW - 2 * DAY, 5.1) for name in ("aa11", "bb22", "cc33")]
    assert unconfirmed(old, {"bb22": (5.1, "success")}, NOW) == [old[0], old[2]]
    assert unconfirmed([], {}, NOW) == []


@pytest.mark.parametrize(
    ("balance", "fee", "good"),
    [
        (3.3, 0.0, True),
        (3.29999999, 0.0, False),
        (3.4, 0.1, True),
        (3.39, 0.1, False),
        (9.0, None, False),
    ],
)
def test_a_flush_must_bring_a_tenth_more_than_the_minimum(balance, fee, good):
    assert flush_ok(balance, 3.0, fee, True, True, True, True) is good


def test_a_flush_counts_what_the_deposit_page_showed():
    yes = (True,) * 4
    record = RECORD | {"deposit_page_fee": 0.4, "deposit_page_minimum": 4}
    assert flush_ok(4.9, 3.0, 0.1, *yes, record)  # 4.4 arrive, 1.1 times 4
    assert not flush_ok(4.89, 3.0, 0.1, *yes, record)
    assert flush_ok(3.3, 3.0, 0.0, *yes, RECORD)
    assert not flush_ok(4.3, 4.0, 0.0, *yes, RECORD)


@pytest.mark.parametrize("value", [False, None])
@pytest.mark.parametrize("position", range(4))
def test_a_flush_needs_every_yes(position, value):
    flags = [True] * 4
    flags[position] = value
    assert flush_ok(9.0, 3.0, 0.0, *flags) is False
