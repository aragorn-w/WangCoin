"""Whether payouts can reach the exchange, and whether they did.

A deposit below the exchange's minimum is lost for good. Everything here is pure, in
coins and seconds. A time far in the future means that the clock was set back since; it
counts as long ago.

A pool pays nothing below the payout threshold of an address. So a threshold that is
too low for the exchange is no reason not to mine while the address has less than an
eighth of it at the pool: a decision of the market job holds for up to three hours on
an answer that may be half an hour old, so from an eighth of 1 coin the balance stays
below 1 while the cards earn no more than 0.24 coins an hour (0.125 + 3.5 x 0.24 =
0.965, which leaves room for the minutes that stopping the miners may take). Four cards
earn about 0.2.
"""

import math
from dataclasses import dataclass, field

from wangcoin.sources import Account, Payment

DAY_S = 86400
FRESH_S = 1800
DUST = 1e-5  # the pool counts 8 decimals of a coin, Kraken books 6 of PEARL
ARRIVED = ("settled", "success")  # the exchange's words for a deposit it has taken
LEAST_THRESHOLD = {"Pearl": 5}  # by network
CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


@dataclass
class First:
    """The first payout of one coin, pool and address."""

    state: str = "mining"  # mining, waiting, confirming, normal
    since: float = 0.0  # when this state began
    txid: str = ""  # the payout that must arrive
    seen: bool = False  # the pool has known the address, so it must go on knowing it
    blind: bool = False  # in "mining": paused until the pool gives a fresh answer
    told: list[str] = field(default_factory=list)  # what this state gave alerts for


def first_payout(
    f: First, a: Account | None, t: float, arrived: dict, now: float, age: float
) -> tuple[First, list[str]]:
    """The next state and new alerts. a = None: the pool does not know the address."""
    if f.state == "normal":
        return f, []
    seen = f.seen or a is not None
    payments = a.payments if a else []  # true however old the answer is; balances not
    fresh = abs(age) <= FRESH_S and not (a is None and f.seen)
    if not fresh:
        a = None
    state, txid = f.state, f.txid
    if state == "confirming":
        if arrived.get(txid, (0, ""))[1] in ARRIVED:
            state = "normal"
    elif payments:
        state, txid = "confirming", min(payments, key=lambda p: p.ts).txid
    elif state == "waiting":
        if a and not a.pending and a.credited < t:
            state = "mining"
    elif a and _at_least(a.credited + a.pending, 1.2 * t):
        state = "waiting"

    changed = state != f.state
    alerts = {
        p.txid: f"the pool paid {p.amount:g} coins more before the first payout arrived"
        for p in payments
        if p.txid != txid
    }
    if state == "confirming" and not changed and abs(now - f.since) >= DAY_S:
        alerts["late"] = (
            "the first payout has not arrived at the exchange within 24 hours; "
            "mining stays paused until it does"
        )
    if state == "waiting" and not changed and abs(now - f.since) >= 3 * DAY_S:
        alerts["late"] = (
            "the pool has not made the first payout for 3 days; "
            "mining stays paused until it does"
        )
    new = [key for key in alerts if key not in f.told]
    told = new if changed else f.told + new
    since = now if changed else f.since
    blind = state == "mining" and not fresh
    return First(state, since, txid, seen, blind, told), [alerts[key] for key in new]


def may_mine(f: First) -> bool:
    return f.state in ("mining", "normal") and not f.blind


def _at_least(amount: float, least: float) -> bool:
    """Without the error in the last digits of a float. False for a NaN."""
    return round(amount - least, 10) >= 0


def valid_address(address: str, prefix: str) -> bool:
    """Whether it is bech32m (BIP 350) with a 32-byte program of witness version 1."""
    head, data = address[: len(prefix) + 1], address[len(prefix) + 1 :]
    if head != prefix + "1" or len(data) != 1 + 52 + 6 or not set(data) <= set(CHARSET):
        return False
    values = [CHARSET.index(letter) for letter in data]
    letters = [ord(letter) for letter in prefix]
    check = 1
    for value in [c >> 5 for c in letters] + [0] + [c & 31 for c in letters] + values:
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ value
        for bit, generator in enumerate(
            (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
        ):
            if top >> bit & 1:
                check ^= generator
    # 52 letters hold 4 bits more than 32 bytes; they must be zero
    return check == 0x2BC830A3 and values[0] == 1 and not values[52] & 15


def low_threshold(threshold: float, least: float, balance: float | None) -> str:
    """What a threshold means for mining, by the balance of the address at the pool.

    "fine": it is not below `least`. "early": it is, and the balance is less than an
    eighth of it. "stop": else, also when the balance is not known (None).
    """
    if _at_least(threshold, least):
        return "fine"
    if balance is not None and round(threshold / 8 - balance, 10) > 0:  # not for a NaN
        return "early"
    return "stop"


def checks(
    record: dict,
    network: str,
    threshold: float | None,
    minimum: float | None,
    address_ok: bool | None,
    threshold_age: float,
    minimum_age: float,
    payout_fee: float | None,
    payouts_on: bool = True,
    balance: float | None = None,
) -> list[str]:
    """Reasons not to mine. None = no usable answer.

    `record` says what the owner's signed-in deposit page showed. `balance` is what the
    address has at the pool: see low_threshold().
    """
    reasons = [
        f"payout record: {name} is not {wanted!r}"
        for name, wanted in {
            "deposit_page_network": network,
            "deposit_page_memo": "none shown",
            "checksum_ok": True,
            "accepts_mining_payouts": True,
        }.items()
        if record.get(name) != wanted
    ]
    if not record.get("deposit_page_checked"):
        reasons.append("payout record: deposit_page_checked is missing")
    page = {"deposit_page_fee": 0} | record
    for name in ("deposit_page_minimum", "deposit_page_fee"):
        value = page.get(name)
        if type(value) not in (int, float) or not 0 <= value < math.inf:
            reasons.append(f"payout record: {name} is not an amount")
            page[name] = 0
    if threshold is None or abs(threshold_age) >= DAY_S:
        reasons.append("the pool's payout threshold was not read for 24 hours")
    if minimum is None or abs(minimum_age) >= 7 * DAY_S:
        reasons.append("the exchange's deposit minimum was not read for 7 days")
    if payout_fee is None:
        reasons.append("the pool does not say what it takes from a payout")
    if not payouts_on:
        reasons.append("the pool has switched payouts off for the address")
    if address_ok is None:
        reasons.append("the exchange did not say whether the address is still good")
    elif not address_ok:
        reasons.append("the exchange no longer lists the address, or it expires soon")
    if threshold is not None and minimum is not None:
        minimum = max(minimum, page["deposit_page_minimum"])
        least = max(1.5 * minimum, LEAST_THRESHOLD.get(network, 0))
        fees = (payout_fee or 0) + page["deposit_page_fee"]
        low = low_threshold(threshold, least, balance)
        if low == "stop":
            reasons.append(f"the payout threshold is {threshold:g}, below {least:g}")
        elif low == "fine" and not _at_least(threshold - fees, minimum):
            reasons.append("after fees a payout is below the exchange's minimum")
    return reasons


def warnings(minimum_age: float) -> list[str]:
    """What `checks` will object to in a few days."""
    if abs(minimum_age) < 3 * DAY_S:
        return []
    return ["the exchange's deposit minimum was not read for 3 days; 7 stop mining"]


def unconfirmed(
    payments: list[Payment], arrived: dict, now: float, fees: float = 0.0
) -> list[Payment]:
    """Payouts older than a day that the exchange has not credited in full.

    `fees` is what pool and exchange may have taken from each.
    """

    def credited(payment: Payment) -> bool:
        amount, status = arrived.get(payment.txid, (0, ""))
        return status in ARRIVED and -DUST < payment.amount - amount < fees + DUST

    return [p for p in payments if abs(now - p.ts) > DAY_S and not credited(p)]


def flush_ok(
    balance: float,
    minimum: float,
    payout_fee: float | None,
    checks_ok: bool,
    address_ok: bool | None,
    deposits_ok: bool | None,
    last_confirmed: bool | None,
    record: dict | None = None,
) -> bool:
    """Whether the rest may be paid out by lowering the threshold for a moment.

    With `record` the minimum and the fee of the deposit page count as in `checks`.
    """
    flags = (checks_ok, address_ok, deposits_ok, last_confirmed)
    if payout_fee is None or not all(flag is True for flag in flags):
        return False
    page = record or {}
    fees = payout_fee + page.get("deposit_page_fee", 0)
    minimum = max(minimum, page.get("deposit_page_minimum", 0))
    return _at_least(balance - fees, 1.1 * minimum)
