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
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

LARGEST = 5_000_000  # bytes
DAY_S = 86400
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
KRYPTEX = "https://pool.kryptex.com"
KRYPTEX_TICKERS = {"pearl": "prl"}  # our coins, as that pool calls them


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


def ask(opener, request, limit_s: float, page: str | None = None) -> tuple[int, bytes]:
    """Status and body, of an error page too. A message calls the page by `page` if
    given, else by its address.

    The limit covers the name lookup and a slow body, which a socket timeout does not:
    a request that takes longer is left alone in its thread, which ends with the program.
    """
    if limit_s <= 0:
        raise Missing(f"{page or _page(request.full_url)}: no time left")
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
        raise Missing(f"{page or _page(request.full_url)}: no answer")
    if len(answer[0][1]) > LARGEST:
        raise Missing(f"{page or _page(request.full_url)}: too long")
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


def listed(value) -> list:
    """Where a list has to be: an empty answer of another kind says nothing."""
    if not isinstance(value, list):
        raise ValueError("not a list")
    return value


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


def _own(what: str, url: str) -> str:
    with reading(what):
        answer = json.loads(get(url, opener=OPENER_IPV4))
        if not isinstance(answer["ip"], str):  # 151587081 would read as 9.9.9.9
            raise ValueError("not a string")
        address = ipaddress.IPv4Address(answer["ip"])
        if not address.is_global or address.is_multicast:
            raise Missing(f"{what}: not a public address")
        return str(address)


def own_address(coin: str, pool: str = "luckypool") -> str:
    """The public IPv4 address this network has for the pool."""
    if pool == "kryptex":
        return _own("Kryptex's address page", f"{KRYPTEX}/api/v1/my-ip")
    return _own("LuckyPool's address page", _luckypool(coin, "ip"))


# --- Kryptex


def _kryptex(name: str, path: str, also: int = 200) -> tuple[int, object]:
    """Status and content of one page. A message calls the page by `name`: its path
    may hold a wallet address."""
    what, url = f"Kryptex: {name}", f"{KRYPTEX}/{path}"
    status, body = ask(OPENER, urllib.request.Request(url, headers=HEADERS), 15, what)
    if status not in (200, also):
        raise Missing(f"{what}: HTTP {status}")
    with reading(what):
        return status, json.loads(body)


def _height(value) -> int:
    result = positive(value)
    if not result.is_integer():
        raise ValueError("not a whole number")
    return int(result)


def _time(value) -> float:
    """A time in seconds. One of these years in another unit is refused: in
    milliseconds it is after the year 9999, in seconds read as milliseconds in 1970."""
    result = positive(value)
    if result < 1.5e9:  # mid-2017
        raise ValueError("too early")
    datetime.fromtimestamp(result, UTC)  # raises after the year 9999
    return result


@reading("Kryptex: the pool")
def kryptex(ticker: str) -> Pool:
    _, info = _kryptex("info", f"{ticker}/api/v1/pool/info")
    _, page = _kryptex("blocks", f"{ticker}/api/v1/pool/blocks?page=1")
    found = listed(page["results"])
    blocks = sorted([(_height(b["height"]), _time(b["date"])) for b in found])
    if len(blocks) < 2:
        raise Missing("Kryptex: blocks: fewer than two")
    (oldest, first), (newest, last) = blocks[0], blocks[-1]
    # The pool's own block_time is the target. This is how long the network took for
    # a block while the pool found those of its first page, about two hours.
    block_time = positive(last - first) / positive(newest - oldest)
    reward = positive(info["block_reward"])
    # With this, market.score() gives the pool's estimate: the coins of a day for one
    # hash per second, before its fee.
    profit = positive(info["estimated_profit_day"])
    fee = number(info["fee"])
    if fee >= 1:
        raise ValueError("not a fraction")
    return Pool(
        fee=fee,
        payout_fee=0.0,  # the pool pays the network's fee: what it sends arrives
        default_threshold=positive(info["defpay"]),
        net_hs=positive(DAY_S * reward / (block_time * profit)),
        block_time=block_time,
        reward=reward,
        last_block=last,  # the pool's own: it does not say when the network's was
        pool_blocks=[at for _, at in reversed(blocks)],
        height=_height(info["height"]),
    )


def _transaction(name) -> bool:
    """Whether it can be the name of one, in lower case as given: it goes into files
    that everybody may read, and has to be what the exchange calls the deposit."""
    return isinstance(name, str) and bool(re.fullmatch("[0-9a-f]{64}", name))


def _kryptex_payment(entry: dict, address: str) -> Payment:
    if entry["address"] != address:
        raise Missing("Kryptex: payouts: another account")
    # It has left the balance already, and is no payment yet: for about a minute.
    if entry["txid"] in ("", None):
        raise Missing("Kryptex: payouts: a payout is being made")
    if not _transaction(entry["txid"]):
        raise Missing("Kryptex: payouts: not the name of a transaction")
    # The pool pays the network's fee: the payout_fee of 0 rests on it.
    received = positive(entry["received"])
    if round(received - number(entry["amount"]), 8):
        raise Missing("Kryptex: payouts: not all of a payout was sent")
    date = _time(entry["date"])  # the exchange is asked about deposits since then
    return Payment(entry["txid"], date, received)


def _kryptex_worker(entry: dict, address: str) -> tuple[str, Worker]:
    if entry["miner"] != address:
        raise Missing("Kryptex: workers: another account")
    if not isinstance(entry["worker"], str):
        raise Missing("Kryptex: workers: not a name")
    last = 0.0 if entry["last_share"] is None else number(entry["last_share"])
    return entry["worker"], Worker(
        hs_1h=number(entry["avg_hashrate_30m"]),  # it has no figure of an hour
        hashes=0.0,  # nor a counter that only grows
        last_share=_time(last / 1000) if last else 0.0,
    )


@reading("Kryptex: the account")
def kryptex_account(ticker: str, address: str) -> Account | None:
    """None = the pool has never seen the address. Four pages, each with the address
    in its path."""
    api, who = f"{ticker}/api", quote(address, safe="")
    status, settings = _kryptex("settings", f"{api}/v1/miner/settings/{who}", 404)
    _, balance = _kryptex("balance", f"{api}/v1/miner/balance/{who}")
    threshold = number(balance["threshold"])
    held = [number(balance[name]) for name in ("total", "confirmed", "unconfirmed")]
    total, confirmed, unconfirmed = held
    if round(total - confirmed - unconfirmed, 8):
        raise Missing("Kryptex: balance: its parts are not its total")
    if status == 404:
        if settings != {"detail": "Not found."}:
            raise Missing("Kryptex: settings: HTTP 404")
    elif number(settings["threshold"]) != threshold:
        raise Missing("Kryptex: settings and balance name two thresholds")
    # Asked after the balance: a payout that leaves it in between shows here.
    _, payouts = _kryptex("payouts", f"{api}/v1/miner/payouts/{who}?page=1")
    _, workers = _kryptex("workers", f"{api}/v3/miner/workers/{who}")
    working = {}
    for entry in listed(workers["results"]):
        name, worker = _kryptex_worker(entry, address)
        # A name may have two rows: the one with the latest share is the miner's.
        if name not in working or worker.last_share > working[name].last_share:
            working[name] = worker
    payments = [_kryptex_payment(p, address) for p in listed(payouts["results"])]
    if bool(payments) != bool(number(payouts["count"])):
        raise Missing("Kryptex: payouts: its count is not its rows")
    # It has no settings either for an address that has not mined for a day. Only one
    # that it has never seen has nothing on any page. One that mines its first share
    # while the pages are asked may show on some of them: the next run reads it right.
    if status == 404 and (working or (not threshold and not any(held))):
        if working or payments or number(balance["last_active"]):
            raise Missing("Kryptex: the account: its pages disagree")
        return None
    return Account(
        threshold=threshold,
        credited=confirmed,
        pending=unconfirmed,  # for 100 blocks, about 5 hours
        accepted=0,  # it has no counters that only grow
        rejected=0,
        workers=working,
        payments=payments,
    )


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
