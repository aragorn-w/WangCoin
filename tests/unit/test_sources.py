"""The answers in tests/fixtures were recorded on 2026-12-21 and cut short.

Those of Kryptex were recorded on 2026-12-24 and cut short. Their addresses, worker
names and transactions are made up, and so is every amount, date and count in them. The
pool's terms are as recorded: its fees, payout thresholds, share difficulty and the
block time it aims at.
"""

import json
import re
import socket
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from wangcoin import market, payout, sources
from wangcoin.sources import Account, Missing, Payment, Pool, Worker

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ADDRESS = "prl1testaddress"
STATS = "https://pearl.luckypool.io/api/stats"
ACCOUNT = f"https://pearl.luckypool.io/api/stats_address?address={ADDRESS}"
IP = "https://pearl.luckypool.io/api/ip"
TICKER = "https://api.kraken.com/0/public/Ticker?pair=PEARLUSD"
DEPTH = "https://api.kraken.com/0/public/Depth?count=500&pair=PEARLUSD"
PAIR = "https://api.kraken.com/0/public/AssetPairs?pair=PEARLUSD"
ASSET = "https://api.kraken.com/0/public/Assets?asset=PEARL"
STATUS = "https://status.kraken.com/api/v2/components.json"
COINBASE = "https://api.exchange.coinbase.com/products/PEARL-USD/ticker"
PARAMS = (
    "https://raw.githubusercontent.com/pearl-research-labs/pearl/HEAD"
    "/node/chaincfg/params.go"
)
WHATTOMINE = "https://whattomine.com/gpus/49-nvidia-geforce-rtx-3090"
HASHRATE_NO = "https://hashrate.no/gpus/3090"
# Kryptex has the wallet address in the path of its pages.
KX = "https://pool.kryptex.com/prl/api"
KX_ADDRESS = "prl1kxtestaddress"  # made up, as the others are: too short for one
KX_OTHER = "prl1kxotheraddress"
KX_IP = "https://pool.kryptex.com/api/v1/my-ip"
KX_INFO = f"{KX}/v1/pool/info"
KX_BLOCKS = f"{KX}/v1/pool/blocks?page=1"
KX_SETTINGS = f"{KX}/v1/miner/settings/{KX_ADDRESS}"
KX_BALANCE = f"{KX}/v1/miner/balance/{KX_ADDRESS}"
KX_PAYOUTS = f"{KX}/v1/miner/payouts/{KX_ADDRESS}?page=1"
KX_WORKERS = f"{KX}/v3/miner/workers/{KX_ADDRESS}"
RECORDED = {
    STATS: "luckypool_stats.json",
    ACCOUNT: "luckypool_account.json",
    TICKER: "kraken_ticker.json",
    DEPTH: "kraken_depth.json",
    PAIR: "kraken_pair.json",
    ASSET: "kraken_asset.json",
    STATUS: "kraken_status.json",
    COINBASE: "coinbase_ticker.json",
    PARAMS: "pearl_params.go",
    WHATTOMINE: "whattomine.html",
    HASHRATE_NO: "hashrate_no.html",
    KX_IP: "kryptex_my_ip.json",
    KX_INFO: "kryptex_info.json",
    KX_BLOCKS: "kryptex_blocks.json",
    KX_SETTINGS: "kryptex_settings.json",
    KX_BALANCE: "kryptex_balance.json",
    KX_PAYOUTS: "kryptex_payouts.json",
    KX_WORKERS: "kryptex_workers.json",
}
READERS = {
    "luckypool": lambda: sources.luckypool("pearl"),
    "luckypool_account": lambda: sources.luckypool_account("pearl", ADDRESS),
    "own_address": lambda: sources.own_address("pearl"),
    "kraken_bid": lambda: sources.kraken_bid("PEARLUSD"),
    "coinbase_bid": lambda: sources.coinbase_bid("PEARL-USD"),
    "kraken_can_sell": lambda: sources.kraken_can_sell("PEARLUSD", "PEARL"),
    "kraken_deposits_ok": lambda: sources.kraken_deposits_ok("Pearl (PEARL)"),
    "kraken_depth_usd": lambda: sources.kraken_depth_usd("PEARLUSD", 0.02),
    "pearl_fork_height": sources.pearl_fork_height,
    "rankings": sources.rankings,
    "kryptex": lambda: sources.kryptex("prl"),
    "kryptex_account": lambda: sources.kryptex_account("prl", KX_ADDRESS),
    "own_address at kryptex": lambda: sources.own_address("pearl", "kryptex"),
}


class Web:
    """Recorded answers in place of the internet."""

    def __init__(self):
        self.asked = []
        self.pages = {
            url: (200, (FIXTURES / name).read_bytes()) for url, name in RECORDED.items()
        }
        self.pages[IP] = (200, b'{"ip":"9.9.9.9"}')

    def ask(self, _opener, request, _limit_s, _page=None):
        self.asked.append(request.full_url)
        return self.pages[request.full_url]

    def json(self, url):
        return json.loads(self.pages[url][1])

    def change(self, url, new, status=200):
        self.pages[url] = (status, json.dumps(new).encode())


@pytest.fixture
def web(monkeypatch):
    web = Web()
    monkeypatch.setattr(sources, "ask", web.ask)
    return web


# --- get, against a real server on this machine


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers["User-Agent"]))
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", self.server.elsewhere + "/good")
        else:
            self.send_response(500 if self.path.startswith("/broken") else 200)
        self.end_headers()
        if self.path.startswith("/big"):
            self.wfile.write(b"x" * 6_000_000)
        elif self.path == "/drip":
            for _ in range(100):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.05)
        else:
            self.wfile.write(b"SERVER-TEXT")

    def log_message(self, *_args):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass  # the reader gave up, as it should


@pytest.fixture
def servers():
    """Two servers; each one's /moved leads to the other."""
    both = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
    for server, other in zip(both, reversed(both), strict=True):
        server.daemon_threads = True
        server.block_on_close = False
        server.seen = []
        server.url = f"http://127.0.0.1:{server.server_port}"
        server.elsewhere = f"http://127.0.0.1:{other.server_port}"
        threading.Thread(target=server.serve_forever, args=[0.01]).start()
    yield both
    for server in both:
        server.shutdown()
        server.server_close()


def test_get(servers):
    here, _ = servers
    assert sources.get(here.url + "/good") == b"SERVER-TEXT"
    assert here.seen == [("/good", "Mozilla/5.0")]


def test_get_follows_no_redirect(servers):
    here, elsewhere = servers
    with pytest.raises(Missing):
        sources.get(here.url + "/moved")
    assert elsewhere.seen == []


@pytest.mark.parametrize("path", ["/broken", "/big"])
def test_get_without_a_usable_answer(servers, path):
    with pytest.raises(Missing):
        sources.get(servers[0].url + path)


def test_get_takes_no_longer_than_its_limit(servers):
    start = time.monotonic()
    with pytest.raises(Missing):
        sources.get(servers[0].url + "/drip", limit_s=0.3)
    assert time.monotonic() - start < 2


def test_nothing_is_asked_when_no_time_is_left(servers):
    with pytest.raises(Missing):
        sources.get(servers[0].url + "/good", limit_s=0)
    assert servers[0].seen == []


def test_get_with_nobody_there():
    with pytest.raises(Missing):
        sources.get("http://127.0.0.1:9/")


def test_messages_name_the_page_but_no_server_text_and_no_query(servers):
    with pytest.raises(Missing) as caught:
        sources.get(f"{servers[0].url}/broken?address={ADDRESS}")
    text = "".join(traceback.format_exception(caught.value))
    assert "/broken: HTTP 500" in str(caught.value)
    assert "SERVER-TEXT" not in text and ADDRESS not in text


# --- the readers, with recorded answers


def test_luckypool(web):
    pool = sources.luckypool("pearl")
    assert pool == sources.Pool(
        fee=0.01,
        payout_fee=0.0,
        default_threshold=5.0,
        net_hs=9.573563082819568e19,
        block_time=216.20689655172416,
        reward=2078.57804218,
        last_block=1797915420.0,
        pool_blocks=[
            1797914221.0,
            1797913159.0,
            1797911758.0,
            1797904639.0,
            1797903716.0,
        ],
        height=160285,
    )


def test_the_payout_fee_is_in_coins_and_not_the_pools_share(web):
    stats = web.json(STATS)
    stats["config"]["transferFee"] = 5000000
    web.change(STATS, stats)
    pool = sources.luckypool("pearl")
    assert (pool.payout_fee, pool.fee) == (0.05, 0.01)
    del stats["config"]["transferFee"]
    web.change(STATS, stats)
    assert sources.luckypool("pearl").payout_fee is None


def test_blocks_of_solo_miners_are_not_the_pools(web):
    stats = web.json(STATS)
    stats["blocks"][0]["solo"] = True
    web.change(STATS, stats)
    assert sources.luckypool("pearl").pool_blocks[0] == 1797913159.0


@pytest.mark.parametrize(
    ("part", "field"),
    [
        ("config", "coinUnits"),
        ("network", "hashrate"),
        ("network", "blockTime"),
        ("network", "reward"),
        ("network", "height"),
    ],
)
@pytest.mark.parametrize(
    "value", [0, -1, None, "", True, float("nan"), float("inf"), []]
)
def test_a_pool_figure_that_cannot_be(web, part, field, value):
    stats = web.json(STATS)
    stats[part][field] = value
    web.change(STATS, stats)
    with pytest.raises(Missing):
        sources.luckypool("pearl")


def test_luckypool_account(web):
    account = sources.luckypool_account("pearl", ADDRESS)
    assert account.threshold == 10.0
    assert (account.credited, account.pending) == (4.48000001, 11.69000002)
    assert (account.accepted, account.rejected) == (6000, 9)
    assert list(account.workers) == ["w0", "w1", "w2", "w3", "w4"]
    assert account.workers["w1"] == Worker(
        hs_1h=127000000000001,
        hashes=2000000001 * 2**32,
        last_share=1797915600.001,
    )
    assert len(account.payments) == 5
    assert account.payments[1] == Payment("made-up-txid-1", 1797890000.001, 6.12345678)


def test_payouts_switched_off(web):
    account = web.json(ACCOUNT)
    assert sources.luckypool_account("pearl", ADDRESS).payouts_on is True
    account["stats"]["paymentEnabled"] = False
    web.change(ACCOUNT, account)
    assert sources.luckypool_account("pearl", ADDRESS).payouts_on is False


def test_the_answer_must_be_about_the_address_asked_for(web):
    account = web.json(ACCOUNT)
    account["stats"]["wallet"] = "prl1otheraddress"
    web.change(ACCOUNT, account)
    with pytest.raises(Missing) as caught:
        sources.luckypool_account("pearl", ADDRESS)
    assert "prl1" not in str(caught.value)


def test_counters_the_pool_leaves_out_while_they_are_zero(web):
    account = web.json(ACCOUNT)
    del account["stats"]["acceptedShares"], account["stats"]["rejectedShares"]
    del account["workers"][0]["hashes"], account["workers"][0]["lastShare"]
    web.change(ACCOUNT, account)
    account = sources.luckypool_account("pearl", ADDRESS)
    assert (account.accepted, account.rejected) == (0, 0)
    assert account.workers["w0"] == Worker(127000000000000, 0, 0)


@pytest.mark.parametrize("value", [True, -1, "x", None])
def test_a_counter_that_cannot_be(web, value):
    account = web.json(ACCOUNT)
    account["stats"]["rejectedShares"] = value
    web.change(ACCOUNT, account)
    with pytest.raises(Missing):
        sources.luckypool_account("pearl", ADDRESS)


@pytest.mark.parametrize("field", ["paymentThreshold", "unlocked", "locked"])
def test_a_balance_or_threshold_left_out_is_not_zero(web, field):
    account = web.json(ACCOUNT)
    del account["stats"][field]
    web.change(ACCOUNT, account)
    with pytest.raises(Missing):
        sources.luckypool_account("pearl", ADDRESS)


@pytest.mark.parametrize("status", [200, 404])
def test_an_address_the_pool_does_not_know(web, status):
    unknown = (FIXTURES / "luckypool_unknown.json").read_bytes()
    web.pages[ACCOUNT] = (status, unknown)
    assert sources.luckypool_account("pearl", ADDRESS) is None


@pytest.mark.parametrize("status", [404, 429, 500])
def test_any_other_refusal_does_not_mean_unknown(web, status):
    web.change(ACCOUNT, {"error": "SERVER-TEXT"}, status)
    with pytest.raises(Missing):
        sources.luckypool_account("pearl", ADDRESS)


def test_own_address(web):
    assert sources.own_address("pearl") == "9.9.9.9"


def test_own_address_is_asked_for_over_ipv4(monkeypatch):
    """Over IPv6 the site would answer with an address no forwarder can use."""
    used, tried = [], []
    monkeypatch.setattr(
        sources,
        "ask",
        lambda opener, *_: used.append(opener) or (200, b'{"ip":"9.9.9.9"}'),
    )
    sources.own_address("pearl")
    assert used == [sources.OPENER_IPV4]

    def lookup(host, port, *_):  # a site with both kinds; nothing listens there
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    class Socket(socket.socket):
        def connect(self, address):
            tried.append(self.family)
            raise ConnectionRefusedError

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", Socket)
    for opener in (sources.OPENER, sources.OPENER_IPV4):
        with pytest.raises(urllib.error.URLError):
            opener.open("https://localhost:9/", timeout=1)
        tried.append("next")
    both = [socket.AF_INET6, socket.AF_INET, "next"]
    assert tried == [*both, socket.AF_INET, "next"]


@pytest.mark.parametrize(
    "ip", ["10.1.2.3", "127.0.0.1", "224.0.1.1", "2620:fe::fe", "x", 1, None]
)
def test_own_address_must_be_public_and_ipv4(web, ip):
    web.change(IP, {"ip": ip})
    with pytest.raises(Missing):
        sources.own_address("pearl")


def test_bids(web):
    assert sources.kraken_bid("PEARLUSD") == 1.4203
    assert sources.coinbase_bid("PEARL-USD") == 1.4187


def test_the_other_coin_called_prl_is_never_asked_for(web):
    with pytest.raises(Missing):
        sources.coinbase_bid("PRL-USD")
    assert web.asked == []


def test_kraken_can_sell(web):
    assert sources.kraken_can_sell("PEARLUSD", "PEARL") is True


@pytest.mark.parametrize(
    ("url", "key", "field", "value"),
    [
        (PAIR, "PEARLUSD", "status", "cancel_only"),
        (PAIR, "PEARLUSD", "base", "PRL"),
        (ASSET, "PEARL", "status", "withdrawal_only"),
    ],
)
def test_kraken_cannot_sell(web, url, key, field, value):
    answer = web.json(url)
    answer["result"][key][field] = value
    web.change(url, answer)
    assert sources.kraken_can_sell("PEARLUSD", "PEARL") is False


@pytest.mark.parametrize(
    ("url", "error"),
    [(PAIR, "EQuery:Unknown asset pair"), (ASSET, "EQuery:Unknown asset")],
)
def test_kraken_does_not_list_it_any_more(web, url, error):
    web.change(url, {"error": [error]})
    assert sources.kraken_can_sell("PEARLUSD", "PEARL") is False
    with pytest.raises(Missing):
        web.change(TICKER, {"error": [error]})
        sources.kraken_bid("PEARLUSD")


@pytest.mark.parametrize("name", ["kraken_bid", "kraken_can_sell", "kraken_depth_usd"])
def test_an_answer_about_another_pair(web, name):
    for url in (TICKER, PAIR, DEPTH):
        answer = web.json(url)
        answer["result"]["PEARLEUR"] = answer["result"].pop("PEARLUSD")
        web.change(url, answer)
    with pytest.raises(Missing):
        READERS[name]()


def test_an_error_at_kraken_is_not_a_no(web):
    web.change(PAIR, {"error": ["EService:Unavailable"]})
    with pytest.raises(Missing):
        sources.kraken_can_sell("PEARLUSD", "PEARL")


def test_kraken_deposits_ok(web):
    assert sources.kraken_deposits_ok("Pearl (PEARL)") is True
    assert sources.kraken_deposits_ok("Initia (INIT)") is False
    with pytest.raises(Missing):
        sources.kraken_deposits_ok("Pearl")


def test_kraken_depth(web):
    answer = web.json(DEPTH)
    answer["result"]["PEARLUSD"]["bids"] = [
        ["2.00", "10", 1],
        ["1.97", "100", 1],
        ["1.95", "1000", 1],
    ]
    web.change(DEPTH, answer)
    assert sources.kraken_depth_usd("PEARLUSD", 0.02) == pytest.approx(217)
    assert sources.kraken_depth_usd("PEARLUSD", 0.03) == pytest.approx(2167)


def test_kraken_depth_recorded(web):
    assert sources.kraken_depth_usd("PEARLUSD", 0.0005) == pytest.approx(7118.06, 1e-5)


def test_no_fork_height_on_mainnet_although_test_networks_have_one(web):
    assert sources.pearl_fork_height() is None


def fork(web, line):
    text = (FIXTURES / "pearl_params.go").read_text()
    found = "\tSaltedSeedForkHeight: 99000,\n"
    assert found in text
    web.pages[PARAMS] = (200, text.replace(found, found + line + "\n").encode())


@pytest.mark.parametrize(
    ("line", "height"),
    [
        ("\tFp8ForkHeight: 175000,", 175000),
        ("\tFp8ForkHeight:         175_000, // about 1 March", 175000),
        ("\tFp8ForkHeight : 175000,", 175000),
        ("\t/* Fp8ForkHeight: 0,\n\t*/\n\tFp8ForkHeight: 175000,", 175000),
        ("\tFp8ForkHeight: 0,", None),
        ("\t// Fp8ForkHeight: 175000,", None),
    ],
)
def test_fork_height_on_mainnet(web, line, height):
    fork(web, line)
    assert sources.pearl_fork_height() == height


@pytest.mark.parametrize("line", ["\tFp8ForkHeight: mainHeight,", "\tFp8ForkHeight,"])
def test_a_fork_height_that_is_not_a_number(web, line):
    fork(web, line)
    with pytest.raises(Missing):
        sources.pearl_fork_height()


@pytest.mark.parametrize("name", ["Fp8ForkHeight", "MainNetParams"])
def test_a_renamed_field_does_not_mean_that_no_fork_is_set(web, name):
    text = (FIXTURES / "pearl_params.go").read_text().replace(name, "Renamed")
    web.pages[PARAMS] = (200, text.encode())
    with pytest.raises(Missing):
        sources.pearl_fork_height()


def test_rankings(web):
    assert sources.rankings() == {
        "whattomine": {"pearl": 1.58, "quantus": 0.88, "epic": 0.73, "quai": 0.18},
        "hashrate.no": {
            "pearl": 1.62,
            "zano": 0.87,
            "quai": 0.2,
            "abelian": 0.0,
            "ethereumclassic": 0.04,
        },
    }


@pytest.mark.parametrize("url", [WHATTOMINE, HASHRATE_NO])
def test_rankings_need_both_sites(web, url):
    web.pages[url] = (200, b"<html>a new layout</html>")
    with pytest.raises(Missing):
        sources.rankings()


@pytest.mark.parametrize(
    "answer",
    [
        (500, b"SERVER-TEXT"),
        (200, b"<html>SERVER-TEXT</html>"),
        (200, b'{"SERVER-TEXT": [1, 2'),
        (200, b'{"SERVER-TEXT": 1}'),
        (200, b'["SERVER-TEXT"]'),
        (200, b"\xff\xfe"),
        (200, b"[" * 100_000),
        (200, b""),
    ],
)
@pytest.mark.parametrize("name", READERS)
def test_no_reader_makes_anything_of_a_wrong_answer(web, name, answer):
    web.pages = dict.fromkeys(web.pages, answer)
    with pytest.raises(Missing) as caught:
        READERS[name]()
    assert "SERVER-TEXT" not in "".join(traceback.format_exception(caught.value))
    assert ADDRESS not in str(caught.value)
    assert web.asked  # the answer was wrong, not the test's address


@pytest.mark.parametrize("name", READERS)
def test_every_reader_works_with_the_recorded_answers(web, name):
    READERS[name]()


# --- Kryptex

KX_ACCOUNT = [KX_SETTINGS, KX_BALANCE, KX_PAYOUTS, KX_WORKERS]
CREATED = {  # how the pool lists a payout for about a minute after making it
    "date": "1797599900",
    "address": KX_ADDRESS,
    "status": "CREATED",
    "amount": "1.054321090000000000",
    "received": 1.05432109,
    "fee": None,
    "txid": "",
}


def kx_fixture(name):
    return json.loads((FIXTURES / f"kryptex_{name}.json").read_text())


def kryptex_account():
    return sources.kryptex_account("prl", KX_ADDRESS)


def kryptex():
    return sources.kryptex("prl")


def said(error: BaseException) -> str:
    """Everything an error could show: its text, and the errors it came from."""
    texts = []
    while error is not None:
        texts += [repr(error), *traceback.format_exception(error, chain=False)]
        error = error.__cause__ or error.__context__
    return "".join(texts)


def no_answer(reader=kryptex_account) -> str:
    """The text of the Missing that the reader raises. It holds no address."""
    with pytest.raises(Missing) as caught:
        reader()
    assert KX_ADDRESS not in said(caught.value) and "prl1" not in said(caught.value)
    assert "SERVER-TEXT" not in said(caught.value)
    assert str(caught.value).startswith("Kryptex: ")
    return str(caught.value)


def test_the_recorded_answers_of_kryptex_hold_nobodys_address():
    found = set()
    for file in FIXTURES.glob("kryptex_*.json"):
        text = file.read_text()
        runs = re.findall(r"[\d.]+", text)  # whole: 19.9.9.9 is not 9.9.9.9
        assert {run for run in runs if re.search(r"\d+(\.\d+){3}", run)} <= {"9.9.9.9"}
        for name in re.findall(r"[0-9a-f]{64}", text):  # transactions and blocks
            assert len(set(name)) == 1
        found |= set(re.findall(r"prl1\w+", text))
    assert KX_ADDRESS in found and len(found) == 6
    for address in found:  # made up: none is long enough to be an address
        assert len(address) < 24 and not payout.valid_address(address, "prl")


def test_kryptex(web):
    assert kryptex() == Pool(
        fee=0.03,
        payout_fee=0.0,
        default_threshold=1.0,
        net_hs=9.455588661832563e19,
        block_time=205.0,  # 1640 seconds for the 8 blocks from its oldest to newest
        reward=2075.25,
        last_block=1797600000.0,
        pool_blocks=[
            1797600000.0,
            1797599790.0,
            1797599385.0,
            1797598772.0,
            1797598360.0,
        ],
        height=160500,
    )
    assert web.asked == [KX_INFO, KX_BLOCKS]


def test_the_score_at_kryptex_is_its_estimate_less_its_fee(web):
    """However long the network took for its blocks: the estimate goes by the
    difficulty."""
    blocks = web.json(KX_BLOCKS)
    for seconds in (0, 700, 5000):
        blocks["results"][0]["date"] = str(1797600000 + seconds)
        web.change(KX_BLOCKS, blocks)
        pool = kryptex()
        assert pool.block_time == (1640 + seconds) / 8
        assert market.score(1e14, pool, 1.0, 0.0) == pytest.approx(
            1e14 * 9.25e-15 * 0.97, rel=1e-12
        )


def test_the_block_time_is_measured_and_not_the_pools_target(web):
    measured = kryptex()
    web.change(KX_INFO, web.json(KX_INFO) | {"block_time": 60, "net_hashrate": 1})
    assert kryptex() == measured


def test_the_blocks_of_kryptex_may_come_in_any_order(web):
    measured = kryptex()
    blocks = web.json(KX_BLOCKS)
    blocks["results"].reverse()
    web.change(KX_BLOCKS, blocks)
    assert kryptex() == measured


@pytest.mark.parametrize(
    "case", ["none", "one", "one height", "one time", "a time that goes back"]
)
def test_the_time_between_blocks_needs_two_blocks(web, case):
    blocks = web.json(KX_BLOCKS)
    first, second = blocks["results"][:2]
    blocks["results"] = {
        "none": [],
        "one": [first],
        "one height": [first, second | {"height": first["height"]}],
        "one time": [first, second | {"date": first["date"]}],
        "a time that goes back": [first, second | {"date": "1797600001"}],
    }[case]
    web.change(KX_BLOCKS, blocks)
    text = no_answer(kryptex)
    if case in ("none", "one"):
        assert text == "Kryptex: blocks: fewer than two"
    blocks["results"] = [first, second]
    web.change(KX_BLOCKS, blocks)
    assert kryptex().block_time == 210.0


@pytest.mark.parametrize(
    "field", ["defpay", "block_reward", "height", "estimated_profit_day"]
)
@pytest.mark.parametrize(
    "value", [0, -1, None, "", True, float("nan"), float("inf"), [], "left out"]
)
def test_a_figure_of_kryptex_that_cannot_be(web, field, value):
    info = web.json(KX_INFO) | {field: value}
    if value == "left out":
        del info[field]
    web.change(KX_INFO, info)
    no_answer(kryptex)


@pytest.mark.parametrize("value", [-0.01, None, "", True, float("nan"), [], 1, 3])
def test_a_fee_of_kryptex_that_cannot_be(web, value):
    """It is a fraction, 0.03 = 3%: 1 or more is not."""
    web.change(KX_INFO, web.json(KX_INFO) | {"fee": value})
    no_answer(kryptex)


@pytest.mark.parametrize(
    ("url", "height"),
    [
        (KX_BLOCKS, 0.5),
        (KX_BLOCKS, 160496.5),
        (KX_BLOCKS, "160496.5"),
        (KX_INFO, 160500.5),  # the network's: not cut to 160500
    ],
)
def test_the_height_of_a_block_of_kryptex_is_a_whole_number(web, url, height):
    page = web.json(url)
    where = page["results"][2] if url == KX_BLOCKS else page
    measured, whole = kryptex(), float(where["height"])
    where["height"] = height
    web.change(url, page)
    assert no_answer(kryptex) == "Kryptex: the pool: not understood (ValueError)"
    where["height"] = whole
    web.change(url, page)
    assert kryptex() == measured


@pytest.mark.parametrize("field", ["height", "date"])
@pytest.mark.parametrize("value", [0, -1, None, "x", True, "left out"])
def test_a_block_of_kryptex_that_cannot_be(web, field, value):
    blocks = web.json(KX_BLOCKS)
    blocks["results"][2][field] = value
    if value == "left out":
        del blocks["results"][2][field]
    web.change(KX_BLOCKS, blocks)
    no_answer(kryptex)


@pytest.mark.parametrize("unit", ["milliseconds", "seconds / 1000"])
def test_block_dates_of_kryptex_in_another_unit(web, unit):
    blocks = web.json(KX_BLOCKS)
    if unit == "milliseconds":
        for block in blocks["results"]:
            block["date"] = str(int(block["date"]) * 1000)
    else:
        blocks["results"][2]["date"] = "1797596.3"
    web.change(KX_BLOCKS, blocks)
    assert no_answer(kryptex) == "Kryptex: the pool: not understood (ValueError)"


def test_figures_of_kryptex_that_leave_no_network_to_compare_with(web):
    """market.score() divides by it."""
    info = web.json(KX_INFO)
    web.change(KX_INFO, info | {"block_reward": 1e-300, "estimated_profit_day": 1e200})
    no_answer(kryptex)
    web.change(KX_INFO, info | {"block_reward": 1e300, "estimated_profit_day": 1e-300})
    no_answer(kryptex)


def test_kryptex_account(web):
    assert kryptex_account() == Account(
        threshold=1.0,
        credited=0.21000001,
        pending=0.41000002,
        accepted=0,  # it has no counters that only grow
        rejected=0,
        workers={
            "w0": Worker(121000000000000.5, 0.0, 1797599998.0),
            "w1": Worker(118500000000000.25, 0.0, 1797599990.996),
            "w2": Worker(133000000000000.75, 0.0, 1797599997.804),
        },
        payments=[
            Payment("33" * 32, 1797596300.0, 1.03210987),
            Payment("22" * 32, 1797592700.0, 1.02109876),
            Payment("11" * 32, 1797589100.0, 1.01098765),
        ],
        payouts_on=True,
    )


def test_the_account_is_four_pages_with_the_address_in_their_path(web):
    """The balance before the payouts: a payout that leaves it in between shows on
    the later page."""
    kryptex_account()
    assert web.asked == KX_ACCOUNT
    assert all(KX_ADDRESS in url.split("?")[0] for url in web.asked)


def never_seen(web):
    """The four pages about an address that the pool has never seen."""
    web.change(KX_SETTINGS, kx_fixture("unknown"), 404)
    web.change(KX_BALANCE, kx_fixture("balance_unknown"))
    web.change(KX_PAYOUTS, web.json(KX_PAYOUTS) | {"count": 0, "results": []})
    web.change(KX_WORKERS, {"results": []})


def test_an_address_kryptex_has_never_seen(web):
    never_seen(web)
    assert kryptex_account() is None
    assert web.asked == KX_ACCOUNT  # all four, also for None


@pytest.mark.parametrize(
    ("url", "seen"),
    [
        (KX_BALANCE, kx_fixture("balance_unknown") | {"last_active": 1797599998000}),
        (KX_PAYOUTS, kx_fixture("payouts")),
        (KX_WORKERS, kx_fixture("workers")),
    ],
)
def test_pages_of_kryptex_that_disagree_about_an_address(web, url, seen):
    """A first share came in between two of them: the next run reads them right."""
    never_seen(web)
    web.change(url, seen)
    assert no_answer() == "Kryptex: the account: its pages disagree"
    assert web.asked == KX_ACCOUNT


@pytest.mark.parametrize(
    ("known", "count", "rows"), [(True, 1, 0), (True, 0, 1), (False, 1, 0)]
)
def test_a_count_of_payouts_of_kryptex_that_is_not_its_rows(web, known, count, rows):
    """Whether the address is known or not. A count with no row would hide a first
    payout."""
    if not known:
        never_seen(web)
    payouts = kx_fixture("payouts")
    payouts |= {"count": count, "results": payouts["results"][:rows]}
    web.change(KX_PAYOUTS, payouts)
    assert no_answer() == "Kryptex: payouts: its count is not its rows"
    assert web.asked == KX_ACCOUNT


@pytest.mark.parametrize("balance", ["balance", "balance_idle", "balance_unknown"])
def test_a_worker_listed_for_an_address_without_settings(web, balance):
    """Whatever the balance: a first share came in between two of the pages."""
    web.change(KX_SETTINGS, kx_fixture("unknown"), 404)
    web.change(KX_BALANCE, kx_fixture(balance))
    assert no_answer() == "Kryptex: the account: its pages disagree"
    assert web.asked == KX_ACCOUNT


@pytest.mark.parametrize(
    ("url", "row", "text"),
    [
        (KX_PAYOUTS, CREATED, "payouts: a payout is being made"),
        (
            KX_PAYOUTS,
            CREATED | {"txid": "44" * 32, "address": KX_OTHER},
            "payouts: another account",
        ),
        (
            KX_WORKERS,
            kx_fixture("workers")["results"][0] | {"miner": KX_OTHER},
            "workers: another account",
        ),
    ],
)
def test_the_rows_of_kryptex_are_checked_before_an_address_is_unknown(
    web, url, row, text
):
    never_seen(web)
    page = web.json(url) | {"results": [row]}
    if url == KX_PAYOUTS:
        page["count"] = 1
    web.change(url, page)
    assert no_answer() == f"Kryptex: {text}"


def test_an_address_without_a_worker_listed_is_not_unknown(web):
    """About a day after its last share, the pool has no settings of an address and
    lists no worker of it. It keeps its threshold, its balance and its payouts."""
    idle = kx_fixture("balance_idle")
    assert idle["threshold"] == 5.0 and kx_fixture("balance")["threshold"] == 1.0
    web.change(KX_SETTINGS, kx_fixture("unknown"), 404)
    web.change(KX_BALANCE, idle)
    web.change(KX_WORKERS, {"results": []})
    account = kryptex_account()
    assert (account.threshold, account.credited, account.pending) == (5.0, 0.4, 0.0)
    assert account.workers == {} and len(account.payments) == 3
    assert web.asked == KX_ACCOUNT
    web.change(KX_BALANCE, idle | {"confirmed": 0.0, "total": 0.0})
    assert kryptex_account().threshold == 5.0  # nothing is there, and it is known


@pytest.mark.parametrize("field", ["total", "confirmed", "unconfirmed"])
def test_a_balance_without_a_threshold_is_known(web, field):
    """Its threshold of 0 is below any that the payout checks take."""
    web.change(KX_SETTINGS, kx_fixture("unknown"), 404)
    web.change(KX_BALANCE, kx_fixture("balance_unknown") | {"total": 0.25, field: 0.25})
    web.change(KX_WORKERS, {"results": []})
    if field == "total":  # with nothing in its parts
        assert no_answer() == "Kryptex: balance: its parts are not its total"
    else:
        account = kryptex_account()
        assert account.threshold == 0.0 and account.workers == {}
        assert account.credited + account.pending == 0.25


@pytest.mark.parametrize(
    ("total", "confirmed", "unconfirmed"),
    [
        (0.62000002, 0.21000001, 0.41000002),
        (0.62000004, 0.21000001, 0.41000002),
        (0.0, 0.0, 1.0),
    ],
)
def test_a_balance_whose_parts_are_not_its_total(web, total, confirmed, unconfirmed):
    parts = {"total": total, "confirmed": confirmed, "unconfirmed": unconfirmed}
    web.change(KX_BALANCE, kx_fixture("balance") | parts)
    assert no_answer() == "Kryptex: balance: its parts are not its total"
    parts = {"total": 0.3, "confirmed": 0.1, "unconfirmed": 0.2}
    web.change(KX_BALANCE, kx_fixture("balance") | parts)
    assert kryptex_account().credited == 0.1  # 0.3 - 0.1 - 0.2 is not quite 0


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (404, {"detail": "Not found"}),
        (404, {"detail": "SERVER-TEXT"}),
        (404, []),
        (200, {"detail": "Not found."}),
        (403, {"detail": "Not found."}),
        (429, {"detail": "Not found."}),
        (500, {"detail": "Not found."}),
    ],
)
def test_any_other_refusal_of_kryptex_does_not_mean_unknown(web, status, answer):
    never_seen(web)
    web.change(KX_SETTINGS, answer, status)
    text = no_answer()
    if status == 404:
        assert text == "Kryptex: settings: HTTP 404"


def test_a_page_of_kryptex_that_is_gone_does_not_mean_unknown(web):
    web.pages[KX_SETTINGS] = (404, b"<html>Not Found</html>")
    web.change(KX_BALANCE, kx_fixture("balance_unknown"))
    assert no_answer() == "Kryptex: settings: not understood (JSONDecodeError)"


def test_the_threshold_of_kryptex_once_it_is_raised(web):
    web.change(KX_SETTINGS, kx_fixture("settings") | {"threshold": "5.0"})
    web.change(KX_BALANCE, kx_fixture("balance") | {"threshold": 5})
    assert kryptex_account().threshold == 5.0


@pytest.mark.parametrize(
    ("settings", "balance"),
    [(1.0, 5.0), (5.0, 1.0), (1.0, 0.0), (0.0, 1.0), (None, 1.0), (1.0, None)],
)
def test_two_pages_of_kryptex_that_name_two_thresholds(web, settings, balance):
    web.change(KX_SETTINGS, kx_fixture("settings") | {"threshold": settings})
    web.change(KX_BALANCE, kx_fixture("balance") | {"threshold": balance})
    no_answer()
    if None not in (settings, balance):
        assert no_answer() == "Kryptex: settings and balance name two thresholds"


def test_a_threshold_of_0_on_both_pages_is_one_threshold(web):
    """It is below any that the payout checks take."""
    web.change(KX_SETTINGS, kx_fixture("settings") | {"threshold": 0.0})
    web.change(KX_BALANCE, kx_fixture("balance") | {"threshold": 0.0})
    assert kryptex_account().threshold == 0.0


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("field", ["total", "confirmed", "unconfirmed", "threshold"])
@pytest.mark.parametrize(
    "value", [-1, None, "x", True, float("nan"), float("inf"), "left out"]
)
def test_a_balance_of_kryptex_that_cannot_be(web, field, value, known):
    """An unconfirmed of -1 beside a confirmed of 0.9 would read as less than there
    is. Left out is not zero: an address with nothing would read as unknown."""
    if not known:
        never_seen(web)  # with a 0 in place of the value, it would be unknown
    balance = kx_fixture("balance" if known else "balance_unknown") | {field: value}
    if value == "left out":
        del balance[field]
    web.change(KX_BALANCE, balance)
    error = {None: "TypeError", "left out": "KeyError"}.get(value, "ValueError")
    assert no_answer() == f"Kryptex: the account: not understood ({error})"


@pytest.mark.parametrize("txid", ["", None])
@pytest.mark.parametrize("row", [0, 3])
def test_a_payout_without_a_transaction_yet_is_no_answer(web, txid, row):
    """It has left the balance already and is no payment yet, for about a minute.
    Once it has a transaction, it is one."""
    payouts = web.json(KX_PAYOUTS)
    payouts["results"].insert(row, CREATED | {"txid": txid})
    payouts["count"] = len(payouts["results"])
    web.change(KX_PAYOUTS, payouts)
    assert no_answer() == "Kryptex: payouts: a payout is being made"
    payouts["results"][row] |= {"status": "PENDING", "txid": "44" * 32}
    web.change(KX_PAYOUTS, payouts)
    paid = kryptex_account().payments
    assert len(paid) == 4
    assert paid[row] == Payment("44" * 32, 1797599900.0, 1.05432109)


def test_an_account_without_payouts(web):
    web.change(KX_PAYOUTS, web.json(KX_PAYOUTS) | {"count": 0, "results": []})
    account = kryptex_account()
    assert (account.payments, account.credited) == ([], 0.21000001)
    assert account.payouts_on is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("txid", 5),
        ("txid", ["aa"]),
        ("txid", "x"),
        ("txid", KX_ADDRESS),
        ("txid", "a1" * 31 + "a"),
        ("txid", "a1" * 32 + "a"),
        ("txid", "g1" * 32),
        ("txid", "AB" * 32),
        ("txid", "a1" * 32 + "\n"),
        ("txid", False),
        ("txid", 0),
        ("date", "x"),
        ("date", 0),
        ("date", None),
        ("received", "x"),
        ("received", -1),
        ("received", None),
        ("received", 0),  # it would be kept as a payout of nothing
        ("received", 1.02),  # less than the amount: the pool took a fee from it
        ("received", 1.02109875),  # the smallest amount that it counts
        ("received", 1.02109877),
        ("amount", "1.03"),
        ("amount", None),
        ("amount", "x"),
        ("address", KX_OTHER),  # another account's payout
        ("address", None),
        ("txid", "left out"),
        ("received", "left out"),
        ("amount", "left out"),
        ("address", "left out"),
    ],
)
def test_a_payout_of_kryptex_that_cannot_be(web, field, value):
    """Its transaction is named in files that everybody may read: nothing but 64
    hexadecimal digits in lower case is such a name. The payout fee of 0 rests on
    received == amount."""
    payouts = web.json(KX_PAYOUTS)
    payouts["results"][1][field] = value
    if value == "left out":
        del payouts["results"][1][field]
    web.change(KX_PAYOUTS, payouts)
    no_answer()


def test_a_payout_date_that_no_calendar_time_can_hold(web):
    """The exchange is asked about deposits since a payout, as a calendar time. This
    one is in milliseconds."""
    payouts = web.json(KX_PAYOUTS)
    dates = [float(row["date"]) for row in payouts["results"]]
    assert [paid.ts for paid in kryptex_account().payments] == dates
    payouts["results"][0]["date"] = "1797596300000"
    web.change(KX_PAYOUTS, payouts)
    assert no_answer() == "Kryptex: the account: not understood (ValueError)"


@pytest.mark.parametrize(
    ("url", "field", "value"),
    [
        (KX_PAYOUTS, "date", "1797596.3"),  # seconds / 1000
        (KX_WORKERS, "last_share", 1797599998),  # seconds, not milliseconds
    ],
)
def test_a_time_of_the_account_at_kryptex_in_another_unit(web, url, field, value):
    page = web.json(url)
    page["results"][0][field] = value
    web.change(url, page)
    assert no_answer() == "Kryptex: the account: not understood (ValueError)"


@pytest.mark.parametrize("last_share", [None, 0])
def test_a_worker_of_kryptex_without_a_share_yet(web, last_share):
    workers = web.json(KX_WORKERS)
    workers["results"][1] |= {"last_share": last_share, "avg_hashrate_30m": "0"}
    web.change(KX_WORKERS, workers)
    assert kryptex_account().workers["w1"] == Worker(0.0, 0.0, 0.0)


@pytest.mark.parametrize("recent_first", [True, False])
def test_a_worker_of_kryptex_in_two_rows(web, recent_first):
    """The row with the latest share is the one kept, whichever comes first."""
    workers = web.json(KX_WORKERS)
    recent = workers["results"][0]
    for other in (
        {"last_share": None, "avg_hashrate_30m": "0"},
        # An earlier share with more hashes a second: the share decides.
        {"last_share": 1797590000000, "avg_hashrate_30m": "900000000000000"},
    ):
        rows = [recent, recent | other]
        workers["results"] = rows if recent_first else rows[::-1]
        web.change(KX_WORKERS, workers)
        worker = Worker(121000000000000.5, 0.0, 1797599998.0)
        assert kryptex_account().workers == {"w0": worker}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("last_share", value) for value in (-1, "x", True, [], "left out")),
        *(("avg_hashrate_30m", v) for v in (-1, "x", True, [], None, "left out")),
        *(("worker", value) for value in (-1, True, [], None, "left out")),
        ("miner", KX_OTHER),  # another account's worker
        ("miner", "left out"),
    ],
)
def test_a_worker_of_kryptex_that_cannot_be(web, field, value):
    workers = web.json(KX_WORKERS)
    workers["results"][0][field] = value
    if value == "left out":
        del workers["results"][0][field]
    web.change(KX_WORKERS, workers)
    no_answer()


@pytest.mark.parametrize("empty", [{}, "", None, 0])
@pytest.mark.parametrize("url", [KX_BLOCKS, KX_PAYOUTS, KX_WORKERS])
def test_an_empty_answer_of_kryptex_that_is_no_list(web, url, empty):
    """It would say: no block, no payout, no worker."""
    page = web.json(url) | {"results": empty}
    if url == KX_PAYOUTS:
        page["count"] = 0
    web.change(url, page)
    no_answer(kryptex if url == KX_BLOCKS else kryptex_account)
    assert url in web.asked


FAILURES = {
    "HTTP 500": (500, b'{"detail": "SERVER-TEXT"}'),
    "HTTP 429": (429, b'{"detail": "Too many requests."}'),  # asked too often
    "a redirect": (302, b""),
    "no JSON": (200, b"<html>SERVER-TEXT</html>"),
    "half an answer": (200, b'{"SERVER-TEXT": [1, 2'),
    "another answer": (200, b'{"SERVER-TEXT": 1}'),
    "a list": (200, b'["SERVER-TEXT"]'),
    "nothing": (200, b""),
    "no answer": "no answer",
    "too long": "too long",
    "no time left": "no time left",
}
KX_PAGES = {  # what a message calls a page -> where it is, and who asks for it
    "info": (KX_INFO, kryptex),
    "blocks": (KX_BLOCKS, kryptex),
    "settings": (KX_SETTINGS, kryptex_account),
    "balance": (KX_BALANCE, kryptex_account),
    "payouts": (KX_PAYOUTS, kryptex_account),
    "workers": (KX_WORKERS, kryptex_account),
}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("page", KX_PAGES)
def test_no_message_about_kryptex_holds_the_address(web, monkeypatch, page, failure):
    """Whatever page fails, and however."""
    answer, (url, reader), real = FAILURES[failure], KX_PAGES[page], web.ask

    def ask(opener, request, limit_s, named=None):
        if request.full_url == url and isinstance(answer, str):
            real(opener, request, limit_s, named)
            # as sources.ask() says it: by the name given, else by the path of the page
            raise Missing(f"{named or sources._page(request.full_url)}: {answer}")
        return real(opener, request, limit_s, named)

    if not isinstance(answer, str):
        web.pages[url] = answer
    monkeypatch.setattr(sources, "ask", ask)
    text = no_answer(reader)
    assert url in web.asked
    if failure not in ("another answer", "a list"):  # whose fault shows only later
        assert web.asked[-1] == url  # nothing more is asked of a pool that refuses
    if isinstance(answer, str):
        assert text == f"Kryptex: {page}: {answer}"
    elif failure.startswith("HTTP") or failure == "a redirect":
        assert text == f"Kryptex: {page}: HTTP {answer[0]}"


def test_an_account_that_is_refused_costs_one_request(web):
    """The pool refuses all its pages about addresses at once, for most of an hour."""
    for url in KX_ACCOUNT:
        web.pages[url] = FAILURES["HTTP 429"]
    assert no_answer() == "Kryptex: settings: HTTP 429"
    assert web.asked == [KX_SETTINGS]
    assert kryptex()  # the pool's own pages still answer


@pytest.mark.parametrize("way", ["no time left", "no answer", "too long"])
def test_no_missing_is_made_with_the_address_not_even_to_be_replaced(
    servers, monkeypatch, way
):
    """The real ask(), with a server on this machine that it asks without a proxy, or
    with an opener that reaches nobody: it calls the page by its name."""
    here, real, made = servers[0].url, sources.ask, []

    class Nobody:
        def open(self, *_args, **_kwargs):
            raise OSError

    direct = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), sources.NoRedirect
    )
    monkeypatch.setattr(sources, "OPENER", Nobody() if way == "no answer" else direct)
    where = f"{here}/big" if way == "too long" else here
    monkeypatch.setattr(sources, "KRYPTEX", where)
    if way == "no time left":
        monkeypatch.setattr(sources, "ask", lambda o, r, _, p=None: real(o, r, 0, p))

    def make(error, *args):
        made.append(args)
        Exception.__init__(error, *args)

    monkeypatch.setattr(Missing, "__init__", make)
    with pytest.raises(Missing) as caught:
        kryptex_account()
    assert str(caught.value) == f"Kryptex: settings: {way}"
    for error in (caught.value.__cause__, caught.value.__context__):
        assert not (isinstance(error, Missing) and "prl1" in str(error))
    assert made == [(f"Kryptex: settings: {way}",)]


def test_own_address_at_kryptex(web):
    assert web.json(KX_IP).keys() == {"ip", "country", "city"}
    assert sources.own_address("pearl", "kryptex") == "9.9.9.9"
    assert web.asked == [KX_IP]
    assert sources.own_address("pearl") == sources.own_address("pearl", "luckypool")
    assert web.asked == [KX_IP, IP, IP]


def test_own_address_at_kryptex_is_asked_for_over_ipv4(monkeypatch):
    used = []
    monkeypatch.setattr(
        sources,
        "ask",
        lambda opener, *_: used.append(opener) or (200, b'{"ip":"9.9.9.9"}'),
    )
    sources.own_address("pearl", "kryptex")
    assert used == [sources.OPENER_IPV4]


@pytest.mark.parametrize(
    "ip", ["10.1.2.3", "127.0.0.1", "224.0.1.1", "2620:fe::fe", "x", 1, None]
)
def test_own_address_at_kryptex_must_be_public_and_ipv4(web, ip):
    web.change(KX_IP, web.json(KX_IP) | {"ip": ip})
    with pytest.raises(Missing) as caught:
        sources.own_address("pearl", "kryptex")
    assert str(caught.value).startswith("Kryptex's address page: ")


@pytest.mark.parametrize(
    ("pool", "url", "what"),
    [
        ("luckypool", IP, "LuckyPool's address page"),
        ("kryptex", KX_IP, "Kryptex's address page"),
    ],
)
def test_an_address_that_is_a_number_is_not_understood(web, pool, url, what):
    """Python would read 151587081 as 9.9.9.9."""
    web.change(url, {"ip": 151587081})
    with pytest.raises(Missing) as caught:
        sources.own_address("pearl", pool)
    assert str(caught.value) == f"{what}: not understood (ValueError)"
    web.change(url, {"ip": "9.9.9.9"})
    assert sources.own_address("pearl", pool) == "9.9.9.9"
