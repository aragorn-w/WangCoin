"""Reads the owner's deposits at Kraken, with a key that can only look.

The key is used for GET requests to the three paths below and for nothing else.
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from wangcoin.sources import HEADERS, OPENER, Missing, ask, number, positive, reading

HOST = "https://api.kraken.com"
# Kraken's pages disagree. Without a key the first asks for one, the second knows no
# such path (2026-12-21).
BASES = ("", "/0")
METHODS = "/funding/v1/methods/deposit"
ADDRESSES = "/funding/v2/deposit/addresses"
DEPOSITS = "/funding/v1/deposits"
LIMIT_S = 15  # for all pages of one list
PAGES = 10
# An address must stay valid for this long. The market job may use a yes for a day, and
# what it then allows for some hours more.
MARGIN_S = 2 * 86400


def sign(path: str, nonce: str, body: str, secret: str) -> str:
    """`path` with its query, exactly as sent; `body` is empty for a GET."""
    digest = hashlib.sha256((nonce + body).encode()).digest()
    mac = hmac.new(base64.b64decode(secret), path.encode() + digest, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


class Kraken:
    def __init__(self, key: str, secret: str, opener):
        self._key = key
        self._secret = secret
        self._opener = opener
        self._nonce = 0

    @classmethod
    @reading("the Kraken credential")
    def from_credentials(cls) -> "Kraken | None":
        folder = os.environ.get("CREDENTIALS_DIRECTORY")
        if not folder or not (file := Path(folder, "wangcoin-kraken")).exists():
            return None
        saved = json.loads(file.read_text())
        return cls(saved["key"], saved["secret"], OPENER)

    def _get(self, path: str, query: dict, end: float):
        if path not in (METHODS, ADDRESSES, DEPOSITS):
            raise ValueError("not a path this key may be used for")
        for base in BASES:
            target = f"{base}{path}?{urlencode(query)}"
            self._nonce = max(int(time.time() * 1000), self._nonce + 1)
            nonce = str(self._nonce)
            headers = HEADERS | {
                "API-Key": self._key,
                "API-Nonce": nonce,
                "API-Sign": sign(target, nonce, "", self._secret),
            }
            request = urllib.request.Request(HOST + target, headers=headers)
            status, body = ask(self._opener, request, end - time.monotonic())
            if status != 404:
                break
        if status != 200:
            raise Missing(f"Kraken's {path}: HTTP {status}")
        return json.loads(body)

    def _list(self, path: str, field: str, query: dict) -> list[dict]:
        """All pages of a list. An answer of nothing at all is an empty one."""
        query = query | {"limit": 500}
        end = time.monotonic() + LIMIT_S
        rows = []
        for _ in range(PAGES):
            answer = self._get(path, query, end)
            rows += answer[field] if answer else []
            if answer.get("next_cursor") in (None, ""):
                return rows
            query = {"cursor": answer["next_cursor"]}  # nothing else may go with it
        raise Missing(f"Kraken's {path}: more than {PAGES} pages")

    def _methods(self, asset: str) -> list[dict]:
        rows = self._list(METHODS, "methods", _of(asset))
        return [row for row in rows if row["asset"]["name"] == asset]

    @reading("Kraken's deposit methods")
    def minimum(self, asset: str) -> float:
        """The smallest deposit that is credited, by the strictest of its methods."""
        return max(positive(row["minimum_amount"]) for row in self._methods(asset))

    @reading("Kraken's deposit addresses")
    def address_ok(self, asset: str, address: str) -> bool:
        """Whether the address is listed for that coin and does not expire soon."""
        return any(
            row["address_details"].get("crypto", {}).get("address") == address
            and _still(row.get("expire_time"))
            for method in self._methods(asset)
            for row in self._list(
                ADDRESSES, "addresses", {"scope[method_id]": method["method_id"]}
            )
        )

    @reading("Kraken's deposits")
    def arrived(self, asset: str, since: float) -> dict[str, tuple[float, str]]:
        """Transaction id -> (amount, status) of the deposits made since then."""
        start = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self._list(DEPOSITS, "deposits", _of(asset) | {"start_time": start})
        return {
            row["onchain_transaction"]: (number(row["amount"]["amount"]), row["status"])
            for row in rows
            # both are left out while Kraken does not know them yet
            if row.get("onchain_transaction")
            and row.get("amount")
            and row["amount"]["asset"]["name"] == asset
        }


def _of(asset: str) -> dict[str, str]:
    return {"asset[class]": "currency", "asset[name]": asset}


def _still(expiry: str | None) -> bool:
    """A time without its zone raises an error here, as it should."""
    until = datetime.fromtimestamp(time.time() + MARGIN_S, UTC)
    return expiry is None or datetime.fromisoformat(expiry) > until
