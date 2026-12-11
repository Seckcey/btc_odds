"""Kalshi KXBTC15M order-book state, complementary YES/NO ask derivation, and WebSocket seq/gap tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .economics import ONE, ZERO, to_decimal, validate_price, validate_quantity
from .time_utils import parse_utc


MIN_PLAUSIBLE_EXCHANGE_TS_MS = 946_684_800_000  # 2000-01-01T00:00:00Z
_VALIDATED_PRICE_CACHE: dict[str, Decimal] = {}


def _fast_validate_price(raw_price: Any) -> Decimal:
    if type(raw_price) is str:
        cached = _VALIDATED_PRICE_CACHE.get(raw_price)
        if cached is not None:
            return cached
        val = validate_price(raw_price)
        if len(_VALIDATED_PRICE_CACHE) < 12000:
            _VALIDATED_PRICE_CACHE[raw_price] = val
        return val
    return validate_price(raw_price)


def _extract_ws_exchange_ts_ms(
    msg: dict[str, Any],
    envelope: dict[str, Any] | None = None,
) -> tuple[bool, int | None]:
    if isinstance(msg, dict):
        fast_ms = msg.get("ts_ms")
        if type(fast_ms) is int and fast_ms >= MIN_PLAUSIBLE_EXCHANGE_TS_MS:
            return True, fast_ms
    if isinstance(envelope, dict):
        fast_env_ms = envelope.get("sending_ts_ms")
        if type(fast_env_ms) is int and fast_env_ms >= MIN_PLAUSIBLE_EXCHANGE_TS_MS:
            return True, fast_env_ms
    sources = (msg, envelope) if isinstance(envelope, dict) else (msg,)
    for src in sources:
        for ms_key in ("ts_ms", "sending_ts_ms", "timestamp_ms"):
            if ms_key in src:
                raw_ms = src.get(ms_key)
                if raw_ms is None or isinstance(raw_ms, bool):
                    continue
                if isinstance(raw_ms, float) and (not raw_ms.is_integer()):
                    continue
                try:
                    cand_ms = int(raw_ms)
                except (TypeError, ValueError):
                    continue
                if cand_ms >= MIN_PLAUSIBLE_EXCHANGE_TS_MS:
                    return True, cand_ms
        for iso_key in ("ts", "sending_ts", "timestamp"):
            if iso_key in src and src.get(iso_key):
                dt = parse_utc(str(src[iso_key]))
                if dt is not None:
                    cand_ms = int(round(dt.timestamp() * 1000.0))
                    if cand_ms >= MIN_PLAUSIBLE_EXCHANGE_TS_MS:
                        return True, cand_ms
    return False, None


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
    _bids_yes_cache: tuple[tuple[Decimal, Decimal], ...] | None = field(default=None, init=False, repr=False, compare=False)
    _bids_no_cache: tuple[tuple[Decimal, Decimal], ...] | None = field(default=None, init=False, repr=False, compare=False)
    _asks_yes_cache: tuple[tuple[Decimal, Decimal], ...] | None = field(default=None, init=False, repr=False, compare=False)
    _asks_no_cache: tuple[tuple[Decimal, Decimal], ...] | None = field(default=None, init=False, repr=False, compare=False)

    def _invalidate_ladder_cache(self, side: str | None = None) -> None:
        if side == "yes":
            self._bids_yes_cache = None
            self._asks_no_cache = None
        elif side == "no":
            self._bids_no_cache = None
            self._asks_yes_cache = None
        else:
            self._bids_yes_cache = None
            self._bids_no_cache = None
            self._asks_yes_cache = None
            self._asks_no_cache = None

    def _side_map(self, side: str) -> dict[Decimal, Decimal]:
        if side == "yes":
            return self.yes_bids
        if side == "no":
            return self.no_bids
        raise ValueError(f"Unknown orderbook side: {side!r}")

    def _parse_levels(self, raw_levels: Any, target: dict[Decimal, Decimal]) -> None:
        self._invalidate_ladder_cache()
        target.clear()
        if not isinstance(raw_levels, list):
            self.invalid_levels_count += 1
            return
        for entry in raw_levels:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                self.invalid_levels_count += 1
                continue
            try:
                price = _fast_validate_price(entry[0])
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
        envelope: dict[str, Any] | None = None,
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
        _, exch_ms = _extract_ws_exchange_ts_ms(msg, envelope)
        self.exchange_ts_ms = exch_ms
        self.local_received_at_utc = received_at_utc
        self.degraded_gap_detected = False
        self.gap_reason = None

    def apply_ws_delta(
        self,
        msg: dict[str, Any],
        *,
        seq: int,
        received_at_utc: str,
        enforce_book_seq: bool = True,
        envelope: dict[str, Any] | None = None,
    ) -> bool:
        """Apply WebSocket `orderbook_delta` if `seq` is contiguous (or sid-level seq was pre-validated)."""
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
        if enforce_book_seq and seq != self.last_seq + 1:
            self.degraded_gap_detected = True
            self.gap_reason = f"sequence_gap_expected_{self.last_seq + 1}_got_{seq}"
            return False
        if not enforce_book_seq and seq < self.last_seq:
            self.degraded_gap_detected = True
            self.gap_reason = f"non_monotonic_sid_seq_{seq}_lt_{self.last_seq}"
            return False

        side = msg.get("side")
        side_map = self._side_map(str(side))
        price = _fast_validate_price(msg["price_dollars"])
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
        self._invalidate_ladder_cache(str(side))

        self.last_seq = seq
        if "clock" in msg:
            self.last_clock = msg["clock"]
        has_ts, exch_ms = _extract_ws_exchange_ts_ms(msg, envelope)
        if has_ts:
            self.exchange_ts_ms = exch_ms
        self.local_received_at_utc = received_at_utc
        return True

    def immutable_copy(self) -> OrderBookState:
        """Return a detached snapshot copy so mutating live WS books never corrupts historical features."""
        cp = OrderBookState(
            ticker=self.ticker,
            yes_bids=dict(self.yes_bids),
            no_bids=dict(self.no_bids),
            source_mode=self.source_mode,
            last_seq=self.last_seq,
            last_clock=self.last_clock,
            exchange_ts_ms=self.exchange_ts_ms,
            local_received_at_utc=self.local_received_at_utc,
            degraded_gap_detected=self.degraded_gap_detected,
            gap_reason=self.gap_reason,
            invalid_levels_count=self.invalid_levels_count,
        )
        cp._bids_yes_cache = self._bids_yes_cache
        cp._bids_no_cache = self._bids_no_cache
        cp._asks_yes_cache = self._asks_yes_cache
        cp._asks_no_cache = self._asks_no_cache
        return cp

    def _bids_tuple(self, side: str) -> tuple[tuple[Decimal, Decimal], ...]:
        if side == "yes":
            if self._bids_yes_cache is None:
                self._bids_yes_cache = tuple(sorted(self.yes_bids.items(), key=lambda item: item[0], reverse=True))
            return self._bids_yes_cache
        if side == "no":
            if self._bids_no_cache is None:
                self._bids_no_cache = tuple(sorted(self.no_bids.items(), key=lambda item: item[0], reverse=True))
            return self._bids_no_cache
        raise ValueError(f"Unknown orderbook side: {side!r}")

    def best_bid_level(self, side: str) -> tuple[Decimal, Decimal] | None:
        """Return highest (price, size) bid without sorting the full ladder when uncached."""
        if side == "yes" and self._bids_yes_cache is not None:
            return self._bids_yes_cache[0] if self._bids_yes_cache else None
        if side == "no" and self._bids_no_cache is not None:
            return self._bids_no_cache[0] if self._bids_no_cache else None
        side_map = self._side_map(side)
        if not side_map:
            return None
        return max(side_map.items(), key=lambda item: item[0])

    def bids_descending(self, side: str) -> list[tuple[Decimal, Decimal]]:
        """Executable bid ladder sorted highest bid first."""
        return list(self._bids_tuple(side))

    def asks_ascending(self, side: str) -> list[tuple[Decimal, Decimal]]:
        """Complementary ask ladder derived from opposite-side bids: ask(side) = 1 - bid(opposite)."""
        if side == "yes":
            if self._asks_yes_cache is None:
                self._asks_yes_cache = tuple((ONE - price, size) for price, size in self._bids_tuple("no"))
            return list(self._asks_yes_cache)
        if side == "no":
            if self._asks_no_cache is None:
                self._asks_no_cache = tuple((ONE - price, size) for price, size in self._bids_tuple("yes"))
            return list(self._asks_no_cache)
        raise ValueError(f"Unknown orderbook side: {side!r}")

    @property
    def is_usable(self) -> bool:
        return (
            not self.degraded_gap_detected
            and self.invalid_levels_count == 0
            and self.source_mode != "uninitialized"
        )

    @property
    def crossed_book(self) -> bool:
        yb = self.best_bid_level("yes")
        nb = self.best_bid_level("no")
        if yb is None or nb is None:
            return False
        return yb[0] + nb[0] > ONE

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
