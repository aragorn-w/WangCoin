"""What the outside world says: the pool, prices, the exchange, the chain, rankings.

Every reader returns a usable answer or raises Missing.
"""

import contextlib
import functools
import http.client
import ipaddress
import json
import math
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

LARGEST = 5_000_000  # bytes
HEADERS = {"User-Agent": "Mozilla/5.0"}
KRAKEN = "https://api.kraken.com/0/public"
KRAKEN_STATUS = "https://status.kraken.com/api/v2/components.json"
COINBASE = "https://api.exchange.coinbase.com/products"
PEARL_PARAMS = (
    "https://raw.githubusercontent.com/pearl-research-labs/pearl/HEAD"
    "/node/chaincfg/params.go"
)
WHATTOMINE = "https://whattomine.com/gpus/49-nvidia-geforce-rtx-3090"
HASHRATE_NO = "https://hashrate.no/gpus/3090"


class Missing(Exception):
    """No usable answer. The text never holds server data, an address or a key."""


@contextlib.contextmanager
def reading(what: str):
    """Makes Missing of whatever goes wrong with an answer that is not as expected."""
    try:
        yield
    except Missing:
        raise
    except Exception as error:
        raise Missing(f"{what}: not understood ({type(error).__name__})") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A request, and a key in it, goes to the address written here or nowhere."""

    def redirect_request(self, *_args, **_kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class IPv4Only(urllib.request.HTTPSHandler):
    """An IPv4 socket is the only kind that can be bound to 0.0.0.0."""

    def https_open(self, request):
        connection = functools.partial(
            http.client.HTTPSConnection, source_address=("0.0.0.0", 0)
        )
        return self.do_open(connection, request, context=self._context)


OPENER_IPV4 = urllib.request.build_opener(NoRedirect, IPv4Only)


def _page(url: str) -> str:
    """The address for a message: without the query, which may hold a wallet address."""
    return f"{urlsplit(url).hostname}{urlsplit(url).path}"


def ask(opener, request, limit_s: float) -> tuple[int, bytes]:
    """Status and body, of an error page too.

    The limit covers the name lookup and a slow body, which a socket timeout does not:
    a request that takes longer is left alone in its thread, which ends with the program.
    """
    if limit_s <= 0:
        raise Missing(f"{_page(request.full_url)}: no time left")
    answer = []

    def work():
        with contextlib.suppress(Exception):
            try:
                response = opener.open(request, timeout=limit_s)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                answer.append((response.status, response.read(LARGEST + 1)))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(limit_s)
    if not answer:
        raise Missing(f"{_page(request.full_url)}: no answer")
    if len(answer[0][1]) > LARGEST:
        raise Missing(f"{_page(request.full_url)}: too long")
    return answer[0]


def _ask(url: str, limit_s: float = 15, opener=OPENER) -> tuple[int, bytes]:
    return ask(opener, urllib.request.Request(url, headers=HEADERS), limit_s)


def get(url: str, limit_s: float = 15, opener=OPENER) -> bytes:
    status, body = _ask(url, limit_s, opener)
    if status != 200:
        raise Missing(f"{_page(url)}: HTTP {status}")
    return body


def _json(url: str):
    return json.loads(get(url))


def number(value) -> float:
    result = float(value)
    if isinstance(value, bool) or not 0 <= result < math.inf:  # NaN, too
        raise ValueError("not a usable number")
    return result


def positive(value) -> float:
    result = number(value)
    if not result:
        raise ValueError("zero")
    return result


# --- LuckyPool


@dataclass(frozen=True)
class Pool:
    """In coins, seconds and hashes per second."""

    fee: float  # the pool's share, 0.01 = 1%
    payout_fee: float | None  # coins taken from each payout; None = not published
    default_threshold: float
    net_hs: float
    block_time: float
    reward: float
    last_block: float  # when the network found its last block
    pool_blocks: list[float]  # when the pool found its own, newest first
    height: int = 0  # of the network's last block


@dataclass(frozen=True)
class Worker:
    hs_1h: float
    hashes: float  # credited so far
    last_share: float  # 0 = none yet


@dataclass(frozen=True)
class Payment:
    txid: str
    ts: float
    amount: float


@dataclass(frozen=True)
class Account:
    threshold: float
    credited: float
    pending: float
    accepted: int
    rejected: int
    workers: dict[str, Worker]
    payments: list[Payment]
    payouts_on: bool = True  # False = the pool says that it pays this account nothing


def _luckypool(coin: str, page: str) -> str:
    return f"https://{coin}.luckypool.io/api/{page}"


@reading("LuckyPool's statistics")
def luckypool(coin: str) -> Pool:
    answer = _json(_luckypool(coin, "stats"))
    config, network = answer["config"], answer["network"]
    units = positive(config["coinUnits"])
    payout_fee = config.get("transferFee")
    return Pool(
        fee=number(config["fee"]) / 100,
        payout_fee=None if payout_fee is None else number(payout_fee) / units,
        default_threshold=positive(config["defaultPaymentThreshold"]) / units,
        net_hs=positive(network["hashrate"]),
        block_time=positive(network["blockTime"]),
        reward=positive(network["reward"]) / units,
        last_block=positive(network["timestamp"]) / 1000,
        # a solo miner's block pays nobody else
        pool_blocks=[
            positive(block["timestamp"]) / 1000
            for block in answer["blocks"]
            if not block.get("solo")
        ],
        height=int(positive(network["height"])),
    )


def _worker(entry: dict) -> Worker:
    return Worker(
        hs_1h=number(entry["hashrateAvg"]["1h"]),
        # The pool counts in units of difficulty 1, which is 2^32 hashes. It leaves
        # out counters that are still zero.
        hashes=number(entry.get("hashes", 0)) * 2**32,
        last_share=number(entry.get("lastShare", 0)) / 1000,
    )


def _payment(entry: str, units: float) -> Payment:
    ms, txid, amount = entry.split(":")
    return Payment(txid, positive(ms) / 1000, number(amount) / units)


@reading("LuckyPool's account page")
def luckypool_account(coin: str, address: str) -> Account | None:
    """None = the pool does not know the address."""
    url = _luckypool(coin, f"stats_address?address={quote(address)}")
    status, body = _ask(url)
    answer = json.loads(body)
    if status in (200, 404) and answer == {"error": "Address not found"}:
        return None
    if status != 200:
        raise Missing(f"{_page(url)}: HTTP {status}")
    units = positive(_json(_luckypool(coin, "stats"))["config"]["coinUnits"])
    stats = answer["stats"]
    if stats["wallet"] != address:
        raise Missing(f"{_page(url)}: another account")
    return Account(
        threshold=positive(stats["paymentThreshold"]) / units,
        credited=number(stats["unlocked"]) / units,
        pending=number(stats["locked"]) / units,
        accepted=int(number(stats.get("acceptedShares", 0))),
        rejected=int(number(stats.get("rejectedShares", 0))),
        workers={entry["name"]: _worker(entry) for entry in answer["workers"]},
        payments=[_payment(entry, units) for entry in answer["payments"]],
        payouts_on=stats.get("paymentEnabled") is not False,
    )


@reading("LuckyPool's address page")
def own_address(coin: str) -> str:
    """The public IPv4 address this network has for the pool."""
    answer = json.loads(get(_luckypool(coin, "ip"), opener=OPENER_IPV4))
    address = ipaddress.IPv4Address(answer["ip"])
    if not address.is_global or address.is_multicast:
        raise Missing("LuckyPool's address page: not a public address")
    return str(address)


# --- prices, and whether the exchange takes and trades the coin


def _kraken(question: str, name: str) -> dict | None:
    """What the answer says about `name`; None = Kraken has no such pair or asset.

    A pair must be called what Kraken calls it in its answers: "PEARLUSD".
    """
    answer = _json(f"{KRAKEN}/{question}={name}")
    if answer["error"]:
        if answer["error"][0].startswith("EQuery:Unknown asset"):
            return None
        raise Missing("Kraken: an error in place of an answer")
    return answer["result"][name]


@reading("Kraken's price")
def kraken_bid(pair: str) -> float:
    return positive(_kraken("Ticker?pair", pair)["b"][0])


@reading("Coinbase's price")
def coinbase_bid(product: str) -> float:
    if product == "PRL-USD":
        raise Missing("Coinbase's PRL is another coin; Pearl is PEARL")
    return positive(_json(f"{COINBASE}/{product}/ticker")["bid"])


@reading("Kraken's list of pairs")
def kraken_can_sell(pair: str, asset: str) -> bool:
    market = _kraken("AssetPairs?pair", pair)
    if not market or (market["status"], market["base"]) != ("online", asset):
        return False
    coin = _kraken("Assets?asset", asset)
    return bool(coin) and coin["status"] == "enabled"


@reading("Kraken's status page")
def kraken_deposits_ok(component: str) -> bool:
    """`component` as the status page calls the coin, "Pearl (PEARL)"."""
    parts = _json(KRAKEN_STATUS)["components"]
    (status,) = [part["status"] for part in parts if part["name"] == component]
    return status == "operational"


@reading("Kraken's order book")
def kraken_depth_usd(pair: str, within: float) -> float:
    """What the bids within that fraction of the best one would pay."""
    book = _kraken("Depth?count=500&pair", pair)
    bids = [(positive(price), number(size)) for price, size, _ in book["bids"]]
    lowest = max(price for price, _ in bids) * (1 - within)
    return sum(price * size for price, size in bids if price >= lowest)


# --- the chain, and what else could be mined


@reading("Pearl's chain parameters")
def pearl_fork_height() -> int | None:
    """From which block on mainnet needs FP8 proofs; None = not set."""
    code = re.sub(r"(?s)//[^\n]*|/\*.*?\*/", "", get(PEARL_PARAMS).decode())
    if "Fp8ForkHeight" not in code:  # renamed; that is not the same as not set
        raise Missing("Pearl's chain parameters: no fork height in any network")
    mainnet = code[code.index("var MainNetParams =") :]
    mainnet = mainnet[: mainnet.index("\n}")]
    if "Fp8ForkHeight" not in mainnet:
        return None
    return int(re.search(r"\bFp8ForkHeight\s*:([^,\n]*)", mainnet)[1], 0) or None


def _ranking(url: str, row: str, name: str, usd: str) -> dict[str, float]:
    found = {}
    for part in get(url).decode().split(row)[1:]:
        coin, income = re.search(name, part), re.search(usd, part)
        if coin and income:
            # "EPIC-ProgPow" and "Ethereum Classic" -> "epic" and "ethereumclassic"
            key = re.sub(r"\W", "", coin[1].partition("-")[0]).lower()
            value = number(income[1].replace(",", ""))
            found[key] = max(value, found.get(key, 0))
    if not found:
        raise Missing(f"{_page(url)}: no ranking in it")
    return found


@reading("the rankings")
def rankings() -> dict[str, dict[str, float]]:
    """Site -> coin -> gross USD of the last 24 hours for one RTX 3090.

    Coins are lower case letters and digits, without the algorithm some have in their
    name. Of a coin with several algorithms the best counts.
    """
    return {
        "whattomine": _ranking(
            WHATTOMINE,
            row="<tr",
            name=r'<a href="/coins/[^"]*">([^<(]+)\(',
            usd=r"\$[\d.,]+<br>\s*\$([\d.,]+)\s*<",  # now, then 24 hours
        ),
        "hashrate.no": _ranking(
            HASHRATE_NO,
            row="<li>",
            name=r"<div class='name'>([^<]+)<",
            usd=r"Rev\. 24h</div><div class='estimates'>\$([\d.,]+)<",
        ),
    }
