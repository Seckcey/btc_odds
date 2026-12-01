"""Kalshi KXBTC15M order-book state, complementary YES/NO ask derivation, and WebSocket seq/gap tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .economics import ONE, ZERO, to_decimal, validate_price, validate_quantity


@dataclass
class OrderBookState:
    """In-memory L2 book state storing YES bids and NO bids, deriving complementary asks."""

    ticker: str
    yes_bids: dict[Decimal, Decimal] = field(default_factory=dict)
    no_bids: dict[Decimal, Decimal] = field(default_factory=dict)
    source_mode: str = "uninitialized"
    last_seq: int | None = None
    last_clock: int | None = None
    exchange_ts_ms: int | None = None
    local_received_at_utc: str | None = None
    degraded_gap_detected: bool = False
    gap_reason: str | None = None
    invalid_levels_count: int = 0

    def _side_map(self, side: str) -> dict[Decimal, Decimal]:
        if side == "yes":
            return self.yes_bids
        if side == "no":
            return self.no_bids
        raise ValueError(f"Unknown orderbook side: {side!r}")

    def _parse_levels(self, raw_levels: Any, target: dict[Decimal, Decimal]) -> None:
        target.clear()
        if not isinstance(raw_levels, list):
            self.invalid_levels_count += 1
            return
        for entry in raw_levels:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                self.invalid_levels_count += 1
                continue
            try:
                price = validate_price(entry[0])
                size = validate_quantity(entry[1])
            except ValueError:
                self.invalid_levels_count += 1
                continue
            if size > ZERO:
                target[price] = size

    @classmethod
    def from_rest_payload(
        cls,
        ticker: str,
        payload: dict[str, Any],
        *,
        received_at_utc: str,
    ) -> OrderBookState:
        """Build book state from GET /markets/{ticker}/orderbook (`orderbook_fp.{yes,no}_dollars`)."""
        state = cls(
            ticker=ticker,
            source_mode="rest_snapshot",
            exchange_ts_ms=None,
            local_received_at_utc=received_at_utc,
        )
        fp = payload.get("orderbook_fp")
        if not isinstance(fp, dict):
            state.degraded_gap_detected = True
            state.gap_reason = "missing_orderbook_fp"
            return state
        state._parse_levels(fp.get("yes_dollars", []), state.yes_bids)
        state._parse_levels(fp.get("no_dollars", []), state.no_bids)
        return state

    def apply_ws_snapshot(
        self,
        msg: dict[str, Any],
        *,
        seq: int,
        received_at_utc: str,
    ) -> None:
        """Apply WebSocket `orderbook_snapshot` (`yes_dollars_fp`/`no_dollars_fp`), clearing any gap state."""
        if msg.get("market_ticker") and msg["market_ticker"] != self.ticker:
            raise ValueError(f"Snapshot ticker mismatch: {msg['market_ticker']} != {self.ticker}")
        self.invalid_levels_count = 0
        self._parse_levels(msg.get("yes_dollars_fp", []), self.yes_bids)
        self._parse_levels(msg.get("no_dollars_fp", []), self.no_bids)
        self.source_mode = "ws_stream"
        self.last_seq = seq
        self.last_clock = msg.get("clock")
        self.exchange_ts_ms = msg.get("ts_ms")
        self.local_received_at_utc = received_at_utc
        self.degraded_gap_detected = False
        self.gap_reason = None

    def apply_ws_delta(
        self,
        msg: dict[str, Any],
        *,
        seq: int,
        received_at_utc: str,
    ) -> bool:
        """Apply WebSocket `orderbook_delta` if `seq` is contiguous.

        Returns True if applied cleanly; returns False and marks book degraded on sequence gap
        or missing prior snapshot so callers rebuild via `get_snapshot` before trusting quotes.
        """
        if msg.get("market_ticker") and msg["market_ticker"] != self.ticker:
            raise ValueError(f"Delta ticker mismatch: {msg['market_ticker']} != {self.ticker}")

        if self.degraded_gap_detected:
            return False
        if self.last_seq is None:
            self.degraded_gap_detected = True
            self.gap_reason = f"delta_before_snapshot_seq_{seq}"
            return False
        if seq == self.last_seq:
            # Duplicate seq already processed: ignore idempotently without mutating twice.
            return True
        if seq != self.last_seq + 1:
            self.degraded_gap_detected = True
            self.gap_reason = f"sequence_gap_expected_{self.last_seq + 1}_got_{seq}"
            return False

        side = msg.get("side")
        side_map = self._side_map(str(side))
        price = validate_price(msg["price_dollars"])
        delta = to_decimal(msg["delta_fp"])
        new_size = side_map.get(price, ZERO) + delta
        if new_size < ZERO:
            self.degraded_gap_detected = True
            self.gap_reason = f"negative_level_size_at_{side}_{price}_{new_size}"
            return False
        if new_size == ZERO:
            side_map.pop(price, None)
        else:
            side_map[price] = new_size

        self.last_seq = seq
        if "clock" in msg:
            self.last_clock = msg["clock"]
        if "ts_ms" in msg:
            self.exchange_ts_ms = msg["ts_ms"]
        self.local_received_at_utc = received_at_utc
        return True

    def bids_descending(self, side: str) -> list[tuple[Decimal, Decimal]]:
        """Executable bid ladder sorted highest bid first."""
        side_map = self._side_map(side)
        return sorted(side_map.items(), key=lambda item: item[0], reverse=True)

    def asks_ascending(self, side: str) -> list[tuple[Decimal, Decimal]]:
        """Complementary ask ladder derived from opposite-side bids: ask(side) = 1 - bid(opposite)."""
        opposite = "no" if side == "yes" else "yes"
        return [(ONE - price, size) for price, size in self.bids_descending(opposite)]

    @property
    def is_usable(self) -> bool:
        return (
            not self.degraded_gap_detected
            and self.invalid_levels_count == 0
            and self.source_mode != "uninitialized"
        )

    @property
    def crossed_book(self) -> bool:
        yes_bids = self.bids_descending("yes")
        no_bids = self.bids_descending("no")
        if not yes_bids or not no_bids:
            return False
        return yes_bids[0][0] + no_bids[0][0] > ONE

    def side_summary(self, side: str) -> dict[str, Any]:
        bids = self.bids_descending(side)
        asks = self.asks_ascending(side)
        best_bid = bids[0] if bids else None
        best_ask = asks[0] if asks else None
        total_bid_depth = sum((sz for _, sz in bids), ZERO)
        total_ask_depth = sum((sz for _, sz in asks), ZERO)
        return {
            "bid_dollars": format(best_bid[0], "f") if best_bid else None,
            "bid_size_contracts": format(best_bid[1], "f") if best_bid else None,
            "ask_dollars": format(best_ask[0], "f") if best_ask else None,
            "ask_size_contracts": format(best_ask[1], "f") if best_ask else None,
            "spread_dollars": format(best_ask[0] - best_bid[0], "f") if (best_bid and best_ask) else None,
            "bid_levels": len(bids),
            "ask_levels": len(asks),
            "bid_depth_contracts": format(total_bid_depth, "f"),
            "ask_depth_contracts": format(total_ask_depth, "f"),
        }

    def summary_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "source_mode": self.source_mode,
            "usable": self.is_usable,
            "degraded_gap_detected": self.degraded_gap_detected,
            "gap_reason": self.gap_reason,
            "invalid_levels_count": self.invalid_levels_count,
            "crossed_book": self.crossed_book,
            "exchange_ts_ms": self.exchange_ts_ms,
            "exchange_ts_available": self.exchange_ts_ms is not None,
            "local_received_at_utc": self.local_received_at_utc,
            "last_seq": self.last_seq,
            "last_clock": self.last_clock,
            "yes": self.side_summary("yes"),
            "no": self.side_summary("no"),
        }
