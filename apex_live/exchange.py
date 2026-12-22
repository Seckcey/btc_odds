"""Small, fixed-origin Kalshi adapter. Never initiates deposits or withdrawals."""

from __future__ import annotations

from base64 import b64encode
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal as D
import re
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
import httpx

from kalshi_btc_lab.time_utils import parse_utc


ORIGIN = "https://external-api.kalshi.com"
BASE = "/trade-api/v2"
SERIES = "KXBTC15M"
MARKET = re.compile(r"KXBTC15M-[0-9]{2}[A-Z]{3}[0-9]{6}-[0-9]{2}")


class Review(Exception):
    """An exchange fact needs verification. Messages contain no response bodies or credentials."""


class Expired(Exception):
    """The time for a purchase ran out before this request left. Nothing was sent."""


_limit = ContextVar("limit", default=None)


@contextmanager
def within(seconds_left):
    """Requests made inside this block, by this thread, leave only while `seconds_left()` is above zero."""
    token = _limit.set(seconds_left)
    try:
        yield
    finally:
        _limit.reset(token)


def time_left():
    limit = _limit.get()
    if limit is None:
        return None
    seconds = limit()
    if seconds <= 0:
        raise Expired
    return seconds


def leaving(event, info):
    """httpx calls this as it works. Connecting takes time too, so look once more just before the first byte goes out."""
    if event.endswith("send_request_headers.started"):
        time_left()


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
        timeout, extensions, seconds = httpx.USE_CLIENT_DEFAULT, None, time_left()
        if seconds is not None:
            # An order that has left keeps the full time for its answer. Only the way out is limited.
            seconds = min(3, seconds)
            timeout, extensions = httpx.Timeout(3 if order is not None else seconds, connect=seconds), {"trace": leaving}
        res = self.http.request(verb, ORIGIN + BASE + path, params=params, headers=headers, json=order,
                                timeout=timeout, extensions=extensions)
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
                check(row["ticker"] == ticker and row.get("subaccount_number") in (None, 0)
                      and row.get("subaccount") in (None, 0))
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
        # A verified identity is useful even when the fills endpoint is behind.
        # An operator-entered ID alone must never become a saved receipt.
        check(amount(req["count"]) == amount(order["initial_count_fp"]))
        waiting = {"waiting": True, "order_id": order["order_id"]}
        if order["status"] not in ("canceled", "executed"):
            return waiting
        filled = amount(order["fill_count_fp"])
        check(filled <= amount(req["count"]))
        cost = qty = fees = D(0)
        seen = set()
        if (order.get("remaining_count_fp") is None or amount(order["remaining_count_fp"])
                or (order["status"] == "executed" and not filled)):
            return waiting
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
                return waiting
        return {"qty": str(qty), "gross": str(cost), "fees": str(fees), "order_id": order["order_id"]}

    def _remaining_fills(self, pos, recorded):
        """Remove only fills matched to our ledger, including exact fees."""
        ticker = pos["ticker"]
        self.check_position(ticker, D(0), allow_closed=True)
        purchase = "bid" if pos["side"] == "yes" else "ask"
        seen, known = set(), {}
        for row in recorded:
            check(row["order_id"] not in known)
            known[row["order_id"]] = (row["action"], amount(row["qty"]),
                                      amount(row["gross"]), amount(row["fees"]))
        check(any(row[0] == "Bought" for row in known.values()))
        check(sum((row[1] if row[0] == "Bought" else -row[1]) for row in known.values()) == amount(pos["qty"]))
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
        return actual

    def verified_manual_exit(self, pos, recorded):
        """Match the entire round before importing a fully closed position."""
        actual = self._remaining_fills(pos, recorded)
        check(actual and all(row[0] == "Sold" for row in actual.values()))
        n, gross, fee = (sum(row[i] for row in actual.values()) for i in (1,2,3))
        check(n == amount(pos["qty"]), "Kalshi has not confirmed a complete sale of the remaining contracts.")
        orders = [dict(action="Sold", order_id=oid, side=pos["side"], qty=str(row[1]),
                       gross=str(row[2]), fees=str(row[3])) for oid,row in actual.items()]
        return dict(qty=str(n), gross=str(gross), fees=str(fee), order_ids=sorted(actual), orders=orders)

    def verified_unsent_exit(self, pos, pending, recorded):
        """A settled position can prove that a missing exit sold nothing."""
        req = pending["payload"]
        check(req["ticker"] == pos["ticker"] and req["reduce_only"] is True
              and not pending.get("order_id") and pending["outcome"] == pos["side"]
              and 0 < amount(req["count"]) <= amount(pos["qty"]))
        payout = self.settlement(pos)
        if payout is None:
            return None
        if self._only_recorded_orders(pos, req, recorded):
            return payout

    def verified_unsent_buy(self, pos, pending, recorded):
        """Only a finalized binary market and a fully accounted-for portfolio can clear a lost buy."""
        req = pending["payload"]
        ticker = req["ticker"]
        check(MARKET.fullmatch(ticker) and req["reduce_only"] is False
              and not pending.get("order_id") and pending["reason"] == "buy")
        market = self.request("/markets/" + ticker)["market"]
        check(market["ticker"] == ticker and parse_utc(market["close_time"]) == parse_utc(pending["close"]))
        if (market.get("status") != "finalized" or market.get("result") not in ("yes", "no")
                or not market.get("settlement_ts")):
            return False
        check(parse_utc(market["settlement_ts"]) >= parse_utc(pending["close"]))
        if pos:
            check(pos["ticker"] == ticker and pos["side"] == pending["outcome"])
            payout = self.settlement(pos)
            if payout is None:
                return False
            check(payout == (amount(pos["qty"]) if market["result"] == pos["side"] else 0))
        else:
            # There should be no settlement when no contracts went to expiration.
            if list(self.pages("settlements", "settlements", ticker)):
                return False
            pos = dict(ticker=ticker, side=pending["outcome"], qty="0")
        return self._only_recorded_orders(pos, req, recorded)

    def _only_recorded_orders(self, pos, req, recorded):
        # After settlement a normal position query can omit the closed market.
        # Require the complete terminal order inventory AND the fill history.
        rows = {r["order_id"]: r for r in recorded}
        seen = set()
        for order in self.pages("orders", "orders", pos["ticker"]):
            oid = order["order_id"]
            check(oid and oid not in seen and order.get("subaccount_number") in (None, 0))
            seen.add(oid)
            if order["client_order_id"] == req["client_order_id"]:
                return None  # The next ordinary reconciliation owns this order.
            check(order["status"] in ("canceled", "executed") and not amount(order["remaining_count_fp"]))
            count = amount(order["fill_count_fp"])
            if not count and order["status"] == "canceled":
                continue
            row = rows.pop(oid, None)
            check(row is not None and count == amount(row["qty"]) and count <= amount(order["initial_count_fp"]))
            bid = (row["action"] == "Bought") == (pos["side"] == "yes")
            check(order["book_side"] == ("bid" if bid else "ask"))
        check(not rows)
        if recorded:
            check(not self._remaining_fills(pos, recorded))
        else:
            self.check_position(pos["ticker"], D(0))
            check(not list(self.pages("fills", "fills", pos["ticker"])))
        return True

    def settlement(self, pos):
        rows = list(self.pages("settlements", "settlements", pos["ticker"]))
        if not rows:
            return None
        check(len(rows) == 1)
        result = rows[0]
        quantity = amount(pos["qty"])
        side = pos["side"]
        settled = parse_utc(result["settled_time"])
        check(settled and settled >= parse_utc(pos["close"]))
        check(result.get("subaccount_number") in (None, 0) and result["market_result"] in ("yes", "no"))
        check(amount(result[side + "_count_fp"]) == quantity and quantity > 0)
        check(amount(result["no_count_fp" if side == "yes" else "yes_count_fp"]) == 0)
        revenue = amount(result["revenue_dollars"])
        check(revenue == (quantity if result["market_result"] == side else D(0)))
        return revenue
