"""Small, fixed-origin Kalshi adapter. Never initiates deposits or withdrawals."""

from __future__ import annotations

from base64 import b64encode
from decimal import Decimal as D
import re
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
import httpx


ORIGIN = "https://external-api.kalshi.com"
BASE = "/trade-api/v2"
SERIES = "KXBTC15M"
MARKET = re.compile(r"KXBTC15M-[0-9]{2}[A-Z]{3}[0-9]{6}-[0-9]{2}")


class Review(Exception):
    """An exchange fact needs verification. Messages contain no response bodies or credentials."""


def check(valid, message="Check your Kalshi order history before continuing."):
    if not valid:
        raise Review(message)


def amount(value, *, signed=False):
    result = D(str(value))
    check(result.is_finite() and (signed or result >= 0))
    return result


class Exchange:
    def __init__(self, key_id: str, pem: bytes, *, transport=None):
        check(bool(re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key_id)), "Check the key ID.")
        self.key_id = key_id
        self.key = serialization.load_pem_private_key(pem, password=None)
        check(isinstance(self.key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)), "Unsupported signing key.")
        self.http = httpx.Client(transport=transport, timeout=3, follow_redirects=False, trust_env=False)

    def request(self, path, *, params=None, order=None):
        verb = "POST" if order is not None else "GET"
        check(verb == "GET" or path == "/portfolio/events/orders")
        stamp = str(time.time_ns() // 1_000_000)
        message = f"{stamp}{verb}{BASE}{path}".encode()
        if isinstance(self.key, rsa.RSAPrivateKey):
            algo = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
            signature = self.key.sign(message, algo, hashes.SHA256())
        else:
            signature = self.key.sign(message)
        headers = {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": stamp,
                   "KALSHI-ACCESS-SIGNATURE": b64encode(signature).decode()}
        res = self.http.request(verb, ORIGIN + BASE + path, params=params, headers=headers, json=order)
        res.raise_for_status()
        return res.json()

    def series(self):
        spec = self.request("/series/" + SERIES)["series"]
        check(spec["ticker"] == SERIES and spec["fee_type"] == "quadratic"
              and amount(spec["fee_multiplier"]) == 1, "The fee rules changed. Review them before trading.")
        n = spec["exchange_index"]
        check(type(n) is int and n >= 0)
        return n

    def balance(self):
        shard = self.series()
        raw = self.request("/portfolio/balance", params={"subaccount": 0, "exchange_index": shard})
        return amount(raw["balance_dollars"])

    def market(self, ticker):
        check(MARKET.fullmatch(ticker))
        market = self.request("/markets/" + ticker)["market"]
        check(market["ticker"] == ticker and market["status"] == "active", "The round is no longer open.")
        return market

    def pages(self, path, field, ticker, **filters):
        check(MARKET.fullmatch(ticker))
        params = {"ticker": ticker, "subaccount": 0, **filters}
        seen = set()
        while True:
            result = self.request("/portfolio/" + path, params=params)
            check(isinstance(result[field], list))
            for row in result[field]:
                check(row["ticker"] == ticker)
                yield row
            cursor = result.get("cursor")
            if not cursor:
                break
            check(cursor not in seen and len(seen) < 100)
            seen.add(cursor)
            params["cursor"] = cursor

    def check_position(self, ticker, expected, *, allow_closed=False):
        positions = list(self.pages("positions", "market_positions", ticker))
        check(len(positions) <= 1)
        value = amount(positions[0]["position_fp"], signed=True) if positions else D(0)
        check(value == expected, "Your Kalshi position does not match this recipe. Check it on Kalshi.")
        if not expected and positions and not allow_closed:
            check(amount(positions[0]["total_traded_dollars"]) == 0, "You already traded in this round.")
        check(not list(self.pages("orders", "orders", ticker, status="resting")),
              "There is another open order in this round. Check it on Kalshi.")

    def submit(self, payload):
        check(MARKET.fullmatch(payload["ticker"]) and payload["time_in_force"] == "immediate_or_cancel")
        return self.request("/portfolio/events/orders", order=payload)

    def resolve(self, intent):
        """Read back the terminal order and exact fills. An unknown outcome never triggers a retry."""
        req = intent["payload"]
        ticker = req["ticker"]
        matches = [o for o in self.pages("orders", "orders", ticker)
                   if o.get("client_order_id") == req["client_order_id"]]
        if not matches and intent.get("order_id"):
            # A receipt can precede the portfolio list. Never infer a rejection
            # from an empty page, a timeout, or even a direct 404.
            oid = intent["order_id"]
            check(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", oid))
            try:
                exact = self.request("/portfolio/orders/" + oid)["order"]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    return None
                raise
            check(exact["ticker"] == ticker and exact["client_order_id"] == req["client_order_id"])
            matches = [exact]
        if not matches:
            return None
        check(len(matches) == 1)
        order = matches[0]
        check(order["order_id"] and order["book_side"] == req["side"]
              and order.get("subaccount_number") in (None, 0))
        if intent.get("order_id"):
            check(intent["order_id"] == order["order_id"])
        if order["status"] not in ("canceled", "executed"):
            return None
        filled = amount(order["fill_count_fp"])
        check(filled <= amount(req["count"]) == amount(order["initial_count_fp"]))
        cost = qty = fees = D(0)
        seen = set()
        if amount(order.get("remaining_count_fp", 0)) or (order["status"] == "executed" and not filled):
            return None
        if filled:
            for f in self.pages("fills", "fills", ticker, order_id=order["order_id"]):
                check(f["order_id"] == order["order_id"] and f["book_side"] == req["side"]
                      and f.get("subaccount_number") in (None, 0))
                check(f["fill_id"] and f["fill_id"] not in seen)
                seen.add(f["fill_id"])
                price = amount(f[intent["outcome"] + "_price_dollars"])
                n = amount(f["count_fp"])
                check(n > 0 and 0 < price < 1)
                limit = amount(intent["limit"])
                check(price >= limit if req["reduce_only"] else price <= limit)
                qty += n
                cost += price * n
                fees += amount(f["fee_cost"])
            if qty != filled:
                return None
        return {"qty": str(qty), "gross": str(cost), "fees": str(fees), "order_id": order["order_id"]}

    def verified_manual_exit(self, pos, recorded):
        """Match the entire round before importing a fully closed position."""
        ticker = pos["ticker"]
        self.check_position(ticker, D(0), allow_closed=True)
        purchase = "bid" if pos["side"] == "yes" else "ask"
        seen, known = set(), {}
        for row in recorded:
            check(row["order_id"] not in known)
            known[row["order_id"]] = (row["action"], amount(row["qty"]),
                                      amount(row["gross"]), amount(row["fees"]))
        check(sum(row[0] == "Bought" for row in known.values()) == 1)
        actual = {}
        for fill in self.pages("fills", "fills", ticker):
            check(fill["fill_id"] and fill["fill_id"] not in seen and fill.get("subaccount_number") in (None, 0))
            seen.add(fill["fill_id"])
            side, oid = fill["book_side"], fill["order_id"]
            check(oid and side in ("bid","ask"))
            action = "Bought" if side == purchase else "Sold"
            prior, n, gross, fee = actual.get(oid, (action, D(0), D(0), D(0)))
            qty, price = amount(fill["count_fp"]), amount(fill[pos["side"] + "_price_dollars"])
            check(prior == action and qty > 0 and 0 < price < 1)
            actual[oid] = (action, n + qty, gross + qty * price, fee + amount(fill["fee_cost"]))
        for oid, entry in known.items():
            check(actual.pop(oid, None) == entry, "The recorded orders do not match the fills on Kalshi.")
        check(actual and all(row[0] == "Sold" for row in actual.values()))
        n, gross, fee = (sum(row[i] for row in actual.values()) for i in (1,2,3))
        check(n == amount(pos["qty"]), "Kalshi has not confirmed a complete sale of the remaining contracts.")
        return dict(qty=str(n), gross=str(gross), fees=str(fee), order_ids=sorted(actual))

    def settlement(self, pos):
        rows = list(self.pages("settlements", "settlements", pos["ticker"]))
        if not rows:
            return None
        check(len(rows) == 1)
        result = rows[0]
        quantity = amount(pos["qty"])
        check(amount(result[pos["side"] + "_count_fp"]) == quantity)
        revenue = amount(result["revenue_dollars"])
        check(revenue <= quantity)
        return revenue
