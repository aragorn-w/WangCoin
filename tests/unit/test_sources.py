"""The answers in tests/fixtures were recorded on 2026-12-21 and cut short."""

import json
import socket
import threading
import time
import traceback
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from wangcoin import sources
from wangcoin.sources import Missing, Payment, Worker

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
}


class Web:
    """Recorded answers in place of the internet."""

    def __init__(self):
        self.asked = []
        self.pages = {
            url: (200, (FIXTURES / name).read_bytes()) for url, name in RECORDED.items()
        }
        self.pages[IP] = (200, b'{"ip":"9.9.9.9"}')

    def ask(self, _opener, request, _limit_s):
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
        if self.path == "/big":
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
