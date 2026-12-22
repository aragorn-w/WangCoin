"""Answers here follow the examples in Kraken's reference of the funding calls."""

import base64
import hashlib
import hmac
import io
import json
import time
import traceback
import urllib.error
import urllib.response
from urllib.parse import parse_qsl, urlsplit

import pytest

from wangcoin import kraken
from wangcoin.kraken import ADDRESSES, DEPOSITS, METHODS, Kraken
from wangcoin.sources import Missing

KEY = "PUBLIC-HALF"
SECRET = base64.b64encode(b"SECRET-HALF" * 6).decode()
ADDRESS = "prl1testaddress"
NOW = 1797915600.0  # 2026-12-22 05:00 UTC
PEARL = {"class": "currency", "name": "PEARL"}


def method(name="PEARL", method_id="m1", minimum="3"):
    return {
        "asset": {"class": "currency", "name": name},
        "method_id": method_id,
        "method_name": "Standard",
        "minimum_amount": minimum,
    }


def address(value=ADDRESS, **more):
    return {
        "method_id": "m1",
        "address_details": {"crypto": {"address": value}},
    } | more


def deposit(txid="aa11", amount="5.01", status="success", name="PEARL", **more):
    return {
        "deposit_id": "x",
        "status": status,
        "amount": {"asset": {"class": "currency", "name": name}, "amount": amount},
        "create_time": "2026-12-22T04:00:00Z",
        "onchain_transaction": txid,
    } | more


class Server:
    """In place of an opener. `answers` by path; a list is given out one by one."""

    def __init__(self, **answers):
        self.answers = {
            METHODS: {"methods": [method()]},
            ADDRESSES: {"addresses": [address()]},
            DEPOSITS: {"deposits": [deposit()]},
        } | {getattr(kraken, name): answer for name, answer in answers.items()}
        self.requests = []
        self.limits = []

    def open(self, request, timeout):
        self.requests.append(request)
        self.limits.append(timeout)
        path = "/funding" + urlsplit(request.full_url).path.partition("/funding")[2]
        answer = self.answers[path]
        if isinstance(answer, list):
            answer = answer.pop(0)
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        body = io.BytesIO(
            body if isinstance(body, bytes) else json.dumps(body).encode()
        )
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "?", {}, body)
        return urllib.response.addinfourl(body, {}, request.full_url, status)

    def queries(self):
        return [dict(parse_qsl(urlsplit(r.full_url).query)) for r in self.requests]


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)


def client(**answers):
    server = Server(**answers)
    return Kraken(KEY, SECRET, server), server


def test_the_worked_example_of_krakens_guide():
    secret = (
        "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZ"
        "uj6F1huXg=="
    )
    body = (
        "nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy"
        "&volume=1.25"
    )
    assert kraken.sign("/0/private/AddOrder", "1616492376594", body, secret) == (
        "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn"
        "6H8ndwLUQ=="
    )


def expected_signature(signed_path, nonce):
    message = signed_path.encode() + hashlib.sha256(nonce.encode()).digest()
    mac = hmac.new(b"SECRET-HALF" * 6, message, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


def test_a_request_is_signed_with_its_query():
    k, server = client()
    k.minimum("PEARL")
    (request,) = server.requests
    url = urlsplit(request.full_url)
    assert (url.scheme, url.netloc) == ("https", "api.kraken.com")
    assert url.query == "asset%5Bclass%5D=currency&asset%5Bname%5D=PEARL&limit=500"
    nonce = request.get_header("Api-nonce")
    assert nonce == "1797915600000"
    assert request.get_header("Api-key") == KEY
    assert request.get_header("Api-sign") == expected_signature(
        f"{url.path}?{url.query}", nonce
    )


def test_the_nonce_grows_within_one_millisecond_and_when_the_clock_steps_back(
    monkeypatch,
):
    k, server = client()
    k.minimum("PEARL")
    k.minimum("PEARL")
    monkeypatch.setattr(time, "time", lambda: NOW - 3600)
    k.minimum("PEARL")
    nonces = [int(r.get_header("Api-nonce")) for r in server.requests]
    assert nonces == [1797915600000, 1797915600001, 1797915600002]


def test_only_get_requests_to_three_paths():
    k, server = client()
    k.minimum("PEARL")
    k.address_ok("PEARL", ADDRESS)
    k.arrived("PEARL", NOW - 86400)
    paths = {urlsplit(r.full_url).path for r in server.requests}
    assert paths == {
        "/funding/v1/methods/deposit",
        "/funding/v2/deposit/addresses",
        "/funding/v1/deposits",
    }
    assert {(r.get_method(), r.data) for r in server.requests} == {("GET", None)}


@pytest.mark.parametrize(
    "path",
    [
        "/0/private/WalletTransfer",
        "/funding/v1/methods/withdraw",
        "/funding/v1/deposit/address",
        "/funding/v1/deposits/../withdrawals",
        METHODS + "?x=1",
    ],
)
def test_any_other_path_is_refused_before_anything_is_sent(path):
    k, server = client()
    with pytest.raises(ValueError, match="not a path"):
        k._get(path, {}, time.monotonic() + 1)
    assert server.requests == []


def test_the_other_base_after_a_404():
    good = {"methods": [method()]}
    k, server = client(METHODS=[(404, b"{}"), good])
    assert k.minimum("PEARL") == 3
    first, second = (urlsplit(r.full_url) for r in server.requests)
    assert (first.path, second.path) == (METHODS, "/0" + METHODS)
    assert second.netloc == "api.kraken.com"
    nonces = [r.get_header("Api-nonce") for r in server.requests]
    assert int(nonces[1]) > int(nonces[0])
    assert server.requests[1].get_header("Api-sign") == expected_signature(
        f"/0{METHODS}?{second.query}", nonces[1]
    )


def test_minimum():
    k, _ = client()
    assert k.minimum("PEARL") == 3


def test_the_highest_minimum_of_several_methods_and_none_of_another_coin():
    methods = [method(), method("USDC", "m2", "10"), method(minimum="4.5")]
    k, _ = client(METHODS={"methods": methods})
    assert k.minimum("PEARL") == 4.5


@pytest.mark.parametrize(
    "answer",
    [
        {"methods": []},
        {},
        {"methods": [method("USDC")]},
        {"methods": [method(minimum=None)]},
        {"methods": [method(minimum="0")]},
        {"methods": [method(minimum=True)]},
        {"methods": [{k: v for k, v in method().items() if k != "minimum_amount"}]},
    ],
)
def test_no_minimum_is_not_zero(answer):
    k, _ = client(METHODS=answer)
    with pytest.raises(Missing):
        k.minimum("PEARL")


def test_address_ok():
    k, server = client()
    assert k.address_ok("PEARL", ADDRESS) is True
    assert server.queries()[1] == {"scope[method_id]": "m1", "limit": "500"}


@pytest.mark.parametrize(
    ("addresses", "ok"),
    [
        ([], False),
        ([address("prl1otheraddress")], False),
        ([address(expire_time="2026-12-22T04:59:59Z")], False),
        ([address(expire_time="2026-12-24T04:59:59Z")], False),
        ([address(expire_time="2026-12-24T05:00:01.123456789Z")], True),
        ([address(expire_time=None)], True),
        ([address("prl1otheraddress"), address()], True),
        ([{"address_details": {"fiat": {"address": ADDRESS}}}], False),
    ],
)
def test_address_must_be_listed_and_not_expired(addresses, ok):
    k, _ = client(ADDRESSES={"addresses": addresses})
    assert k.address_ok("PEARL", ADDRESS) is ok


@pytest.mark.parametrize("expiry", ["", False, 0, "2027-12-22T05:00:00", "never"])
def test_an_expiry_that_cannot_be_read_is_not_none(expiry):
    k, _ = client(ADDRESSES={"addresses": [address(expire_time=expiry)]})
    with pytest.raises(Missing):
        k.address_ok("PEARL", ADDRESS)


def test_an_address_of_another_coin_does_not_count():
    k, server = client(METHODS={"methods": [method("USDC")]})
    assert k.address_ok("PEARL", ADDRESS) is False
    assert len(server.requests) == 1


def test_arrived():
    deposits = [
        deposit(),
        deposit("bb22", "6", "pending"),
        deposit("cc33", name="USDC"),
        deposit(None),
        {"status": "initial", "deposit_id": "y", "onchain_transaction": "dd44"},
        {"status": "initial", "deposit_id": "z", "amount": deposit()["amount"]},
    ]
    k, server = client(DEPOSITS={"deposits": deposits})
    assert k.arrived("PEARL", NOW - 86400.5) == {
        "aa11": (5.01, "success"),
        "bb22": (6.0, "pending"),
    }
    assert server.queries() == [
        {
            "asset[class]": "currency",
            "asset[name]": "PEARL",
            "start_time": "2026-12-21T04:59:59Z",
            "limit": "500",
        }
    ]


def test_nothing_arrived_yet():
    # Kraken's reference does not say whether an empty list is sent or left out
    assert client(DEPOSITS={"deposits": []})[0].arrived("PEARL", 0) == {}
    assert client(DEPOSITS={})[0].arrived("PEARL", 0) == {}


def test_all_pages_are_read():
    pages = [
        {"deposits": [deposit()], "next_cursor": "c+/1"},
        {"deposits": [deposit("bb22")]},
    ]
    k, server = client(DEPOSITS=pages)
    assert set(k.arrived("PEARL", 0)) == {"aa11", "bb22"}
    assert server.queries()[1] == {"cursor": "c+/1"}


def test_a_list_without_end():
    k, server = client(ADDRESSES={"addresses": [], "next_cursor": "again"})
    with pytest.raises(Missing):
        k.address_ok("PEARL", ADDRESS)
    assert len(server.requests) < 20


def test_a_cursor_that_is_no_text_does_not_end_the_list():
    page = {"methods": [method()], "next_cursor": False}
    k, _ = client(METHODS=[page, (400, b"{}")])
    with pytest.raises(Missing):
        k.minimum("PEARL")


@pytest.mark.parametrize(
    "answer",
    [
        (401, b'{"title": "SERVER-TEXT PUBLIC-HALF"}'),
        (404, b"SERVER-TEXT"),
        (302, b"SERVER-TEXT"),
        (500, b"SERVER-TEXT"),
        b"<html>SERVER-TEXT</html>",
        b'{"SERVER-TEXT',
        {"error": ["EAPI:Invalid key SERVER-TEXT"]},
        (200, b'["SERVER-TEXT"]'),
        {"methods": "SERVER-TEXT", "addresses": 1, "deposits": {"SERVER-TEXT": 1}},
        {"methods": ["SERVER-TEXT"], "addresses": [1], "deposits": [None]},
    ],
)
def test_a_wrong_answer_says_nothing_about_key_or_server(answer):
    calls = (
        lambda k: k.minimum("PEARL"),
        lambda k: k.address_ok("PEARL", ADDRESS),
        lambda k: k.arrived("PEARL", 0),
    )
    for call in calls:
        k, server = client(METHODS=answer, ADDRESSES=answer, DEPOSITS=answer)
        with pytest.raises(Missing) as caught:
            call(k)
        text = "".join(traceback.format_exception(caught.value)) + repr(k)
        for private in ("SERVER-TEXT", KEY, SECRET, "SECRET-HALF", ADDRESS):
            assert private not in text
        assert server.requests


def test_a_key_that_cannot_be_sent_is_not_shown():
    k = Kraken("BAD\nKEY", SECRET, kraken.OPENER)
    with pytest.raises(Missing) as caught:
        k.minimum("PEARL")
    assert "BAD" not in "".join(traceback.format_exception(caught.value))


def test_the_limit_is_for_all_pages_together(monkeypatch):
    seconds = iter(range(0, 6000, 6))
    monkeypatch.setattr(time, "monotonic", lambda: next(seconds))
    k, server = client(DEPOSITS={"deposits": [], "next_cursor": "again"})
    with pytest.raises(Missing):
        k.arrived("PEARL", 0)
    assert server.limits == [9, 3]


def test_from_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert Kraken.from_credentials() is None
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert Kraken.from_credentials() is None
    file = tmp_path / "wangcoin-kraken"
    file.write_text(json.dumps({"key": KEY, "secret": SECRET}) + "\n")
    k = Kraken.from_credentials()
    assert isinstance(k, Kraken)
    assert KEY not in repr(k) and SECRET not in repr(k)


@pytest.mark.parametrize(
    "text", ["", "SECRET-HALF", '{"key": "SECRET-HALF"}', '["SECRET-HALF"]']
)
def test_a_damaged_credential_is_not_shown(tmp_path, monkeypatch, text):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    (tmp_path / "wangcoin-kraken").write_text(text)
    with pytest.raises(Missing) as caught:
        Kraken.from_credentials()
    assert "SECRET-HALF" not in "".join(traceback.format_exception(caught.value))
