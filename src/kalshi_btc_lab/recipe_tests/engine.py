"""One recipe test: its slots, wallet, games and results. Tests share the price reader and nothing else."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import logging

from ..economics import ONE, snap_price_to_grid
from ..lab_accounts import Copy
from ..lab_plan import PERIOD, atomic, boundary, read
from ..lab_results import PENDING, measure
from ..quiet_trial_worker import TrialRound
from ..quiet_trials import TrialQuotes
from ..storage import OperationalStore
from ..time_utils import parse_utc, utc_iso
from .plan import RECIPES, RULES

LOG = logging.getLogger(__name__)
GIVE_UP = timedelta(days=1)  # A result that is still missing by then is recorded as unknown.
# Why a recipe is not buying, from the furthest away to the closest.
LOOKS = ("restart", "broken", "early", "late", "warming", "price", "topped", "jumpy", "slipping", "thin", "close")


class Quotes(TrialQuotes):
    """Keeps the last screened row, so a waiting slot can say what it is waiting for."""
    row = None

    def entry_row(self, book, now, market, fee):
        self.row = super().entry_row(book, now, market, fee)
        return self.row


class Game(TrialRound):
    def __init__(self, market, accounts, *, started_at):
        super().__init__(market, accounts, started_at=started_at)
        self.quotes = Quotes()
        self.restarted = not self.complete
        self.halted = False
        # Like Live's reader, treat the opening as a gap until the first usable price arrives.
        # A game whose prices start 5 seconds late can never be bought.
        self.interrupted = True

    def halt(self, now):
        """Kalshi's record of this game changed or closed. Live drops the game here and buys nothing more in it."""
        self.gap(now)
        self.gaps = max(1, self.gaps)
        self.complete, self.halted = False, True

    def reopen(self, market, now):
        """The game is back. Watch it from here on for sales, but it can never be bought or counted again."""
        again = Game(market, self.accounts, started_at=now)
        for name in ("restarted", "gaps", "samples", "longest_pause", "failed"):
            setattr(again, name, getattr(self, name))
        again.complete = False
        return again


class Slot(Copy):
    """A Fair test slot with two of Live's own rules: a changed fee means no order of any kind, and a price must be one
    the market really trades at."""
    changed_fee = False
    look = None
    ranges = None

    def busy_signal(self, row, market, book, fee):
        found = super().busy_signal(row, market, book, fee)
        return found if found and snap_price_to_grid(found[1], market["price_ranges"]) else None

    def _checked(self, ts, signal):
        if not snap_price_to_grid(signal[1], self.ranges):
            self._failed_check()
            return False
        return super()._checked(ts, signal)

    def on_quote(self, market, book, ts, fee, row):
        self.ranges = market["price_ranges"]
        if book.ticker != self.last_seen:
            self.changed_fee, self.look = False, None
        if fee != ONE:
            if book.ticker != self.last_seen:
                self.last_seen, self.goal_skip, self.signal = book.ticker, False, None
                self.prior_held = self.previous_position()
            self.interrupt(ts)
            self.changed_fee, self.block = True, "fee"
            return
        if self.block == "fee":
            self.block = None
        super().on_quote(market, book, ts, fee, row)

    def watch(self, game, now):
        """Remember the closest this recipe came to buying. Called about once a second, never per price."""
        ticker = game.book.ticker
        if f"{self.id}:{ticker}" in self.broker.episodes or self.last_seen != ticker or not game.last:
            return
        found = self.reason(game, now)
        if self.look is None or LOOKS.index(found["code"]) >= LOOKS.index(self.look["code"]):
            self.look = found
        self.seeing = found

    seeing = None

    def reason(self, game, now):
        spec, book, row = self.screen, game.book, game.quotes.row
        asks = {side: levels[0][0] for side in ("yes", "no") if (levels := book.asks_ascending(side))}
        likely = max(asks, key=asks.get) if asks else None
        seen = dict(side=likely, ask=str(asks[likely]) if likely else None)
        if not game.complete:
            # Live and practice both sit out the rest of a game once its prices were not complete.
            return dict(seen, code="restart" if game.restarted else "broken")
        if (now - game.opened).total_seconds() < spec.min_seconds_elapsed:
            return dict(seen, code="early")
        if (game.close - now).total_seconds() < spec.min_seconds_to_close:
            return dict(seen, code="late")
        if not row or row["usable_books_60s"] < spec.min_usable_books_60s:
            return dict(seen, code="warming")
        sides = [s for s, ask in asks.items() if spec.min_ask - 1e-9 <= ask <= spec.max_ask + 1e-9]
        if not sides:
            return dict(seen, code="price")
        side = sides[0]
        seen = dict(side=side, ask=str(asks[side]))
        toward = row["delta_30_yes"] * (1 if side == "yes" else -1)
        if row[f"max_{side}_bid"] >= spec.max_prior_side_bid:
            return dict(seen, code="topped")
        if row["vol_60"] > spec.max_vol_60s + 1e-9:
            return dict(seen, code="jumpy")
        if toward < spec.min_signed_d30 - 1e-9 or row[f"dip_{side}"] > spec.max_dip_60s + 1e-9:
            return dict(seen, code="slipping")
        audit = row[side]
        if not audit["eligible"] or audit["spread"] > spec.max_spread + 1e-6 or audit["top3_bid_depth"] < spec.min_top3_bid_depth:
            return dict(seen, code="thin")
        return dict(seen, code="close")

    def event(self, ticker):
        found = dict(super().event(ticker), tried=str(self.recipe.entry.contracts))
        if found["state"] == "skip" and self.last_seen == ticker:
            if self.changed_fee:
                found["state"] = "fee"
            found["look"] = self.look
        ep = self.broker.episodes.get(f"{self.id}:{ticker}")
        if ep is not None:
            # What is still held, and who really won. Money back from an early sale says neither.
            found["left"] = str(ep.open_quantity)
            found["won"] = next((h["won"] for h in reversed(ep.history) if h["action"] == "settlement"), None)
        return found


def quality(game, close):
    """Whether this game's prices were complete, and the first reason if not."""
    if game is None:
        return dict(gap=True, issue="restart")
    late = not game.last_sample or (close - game.last_sample).total_seconds() >= 5
    if game.restarted:
        issue = "restart"
    elif not game.samples:
        issue = "none"
    elif not game.complete and not game.gaps:
        issue = "late"
    elif game.gaps or game.longest_pause >= 5 or late or not game.complete:
        issue = "gap"
    else:
        return dict(gap=False, issue=None)
    return dict(gap=True, issue=issue)


class Test:
    """Reopens exactly where it stopped. Finished games never change."""
    __test__ = False  # Not a pytest class.

    def __init__(self, home, plan, now):
        self.plan, self.path = plan, home / "report" / plan["id"]
        self.path.mkdir(parents=True, exist_ok=True)
        self.start, self.end = parse_utc(plan["start"]), parse_utc(plan["end"])
        self.output, self.store = self.path / "result.json", None
        self.result = read(self.output)
        self.finished = bool(self.result and self.result["finished"])
        self.slots, self.games, self.pending, self.recover, self.dirty = [], {}, set(), set(), set()
        self.through = self.trouble = None
        if self.finished:
            return
        if plan["rules"] != RULES:
            # Never reopen a wallet under different rules. Keep what it had.
            self.finished = True
            through = self.result["through"] if self.result else plan["start"]
            self.result = dict(self.result or self.summary(self.start), finished=True, interrupted=True, end=through, updated=utc_iso(now))
            atomic(self.output, self.result)
            return
        self.store = OperationalStore(home / f"{plan['id']}.sqlite3")
        for i, slot in enumerate(plan["slots"], 1):
            self.slots.append(Slot(f"slot{i}", RECIPES[slot["key"]], slot["cash"], slot["size"], self.store, plan, now, self.slots))
        for path in self.path.glob("games-*.json"):
            self.games.update(read(path))
        for ticker, game in self.games.items():
            for slot, event in zip(self.slots, game["slots"], strict=True):
                if event["state"] in PENDING:
                    self.pending.add(ticker)
                if event.get("reason") == "unconfirmed_result":
                    slot.unconfirmed.add(ticker)
        # A stop between a buy and its report must not turn that buy into a skip.
        self.recover = {ep.ticker for slot in self.slots for ep in slot.broker.episodes.values() if ep.ticker not in self.games}
        atomic(self.path / "plan.json", plan)

    def close(self):
        if self.store:
            self.store.close()
            self.store = None
        # The saved files have it all. A finished test keeps only its totals in memory.
        self.slots, self.games, self.pending, self.recover, self.dirty = [], {}, set(), set(), set()

    def plays(self, opened):
        return not self.finished and self.start <= opened < self.end

    def collect(self, ticker, close, game=None, *, expired=False):
        """Write down one finished game. Later calls may only finish what was still open."""
        self.pending.discard(ticker)
        self.recover.discard(ticker)
        saved = self.games.get(ticker)
        if saved is None:
            if game is None and not any(f"{s.id}:{ticker}" in s.broker.episodes for s in self.slots):
                return
            saved = dict(end=utc_iso(close), **quality(game, close), slots=[None] * len(self.slots))
        saved = dict(saved)
        events = list(saved["slots"])
        for i, slot in enumerate(self.slots):
            old = events[i]
            if old and old["state"] not in PENDING:
                continue
            if old and f"{slot.id}:{ticker}" not in slot.broker.episodes:
                events[i] = dict(old, state="unknown", unknown=True, reason="missing_episode", net=None)
                continue
            event = slot.event(ticker)
            if expired and event["state"] in PENDING:
                slot.expire(ticker)
                event.update(state="unknown", unknown=True, reason="unconfirmed_result", net=None)
            if event["state"] in PENDING:
                self.pending.add(ticker)
            failed = old["gap"] if old else bool(game and id(slot) in game.failed)
            if failed and not saved["issue"]:
                saved["issue"] = "slot"
            if failed and not saved["gap"] and not event.get("at"):
                event["state"] = "broken"
            events[i] = dict(event, end=saved["end"], gap=saved["gap"] or failed)
        result = dict(saved, slots=events)
        if result != self.games.get(ticker):
            self.games[ticker] = result
            self.dirty.add(result["end"][:10])

    def waiting(self):
        """Games without a final result, and when each closed. This never needs the recorder's database."""
        for ticker in sorted(self.recover | self.pending):
            orders = (o.market_close_utc for s in self.slots for o in s.broker.orders.values() if o.ticker == ticker)
            yield ticker, parse_utc(self.games[ticker]["end"]) if ticker in self.games else next((parse_utc(c) for c in orders if c), self.end)

    def give_up(self, now):
        """A day after the close the money stays spent. Runs before any result is read, so a late one can never change that."""
        for ticker, close in list(self.waiting()):
            if now >= close + GIVE_UP:
                self.collect(ticker, close, expired=True)

    def settle_late(self, now):
        """Write down games whose results came after the close."""
        for ticker, close in list(self.waiting()):
            if close > now:
                continue
            done = any(slot.broker.episode_meta.get(f"{slot.id}:{ticker}", {}).get("state") != "open"
                       and ticker in self.games and self.games[ticker]["slots"][i]["state"] in PENDING
                       for i, slot in enumerate(self.slots))
            if done or ticker in self.recover:
                self.collect(ticker, close)

    def summary(self, through):
        """Totals per slot. A game left out of comparisons still moved money, so it stays in the wallet."""
        expected = max(0, (through - self.start) // PERIOD)
        games = sorted(self.games.values(), key=lambda g: g["end"])
        rows = []
        for i, chosen in enumerate(self.plan["slots"]):
            events = [g["slots"][i] for g in games]
            stats = measure(events, expected)
            bought = [e for e in events if D(e.get("qty") or 0) > 0]
            size = sum((D(e["qty"]) for e in bought), D(0))
            paid = sum((D(e["price"]) * D(e["qty"]) for e in bought), D(0))
            rows.append(dict(
                chosen, net=str(D(stats["net"]) - D(stats["locked"])), locked=stats["locked"], fees=str(sum((D(e["fee"]) for e in bought), D(0))),
                buys=len(bought), wins=stats["wins"], losses=sum(e["state"] == "closed" and D(e["net"]) < 0 for e in events), finished=stats["trades"],
                tried=str(sum((D(e["tried"]) for e in events if e.get("at")), D(0))), qty=str(size), price=str(paid / size) if size else None,
                drop=stats["drop"], reasons=stats["states"], pending=stats["pending"]))
        counted = sum(not g["issue"] for g in games)
        return dict(id=self.plan["id"], plan=self.plan, through=utc_iso(through), expected=expected, played=len(games), counted=counted,
                    missed=max(0, expected - len(games)),
                    issues={k: sum(g["issue"] == k for g in games) for k in {g["issue"] for g in games} - {None}}, slots=rows)

    def publish(self, through, finished, now):
        for day in sorted(self.dirty):
            atomic(self.path / f"games-{day}.json", {t: g for t, g in self.games.items() if g["end"][:10] == day})
        self.dirty.clear()
        result = dict(self.summary(through), finished=finished, interrupted=False, end=utc_iso(self.end), updated=utc_iso(now))
        atomic(self.output, result)
        self.result, self.through, self.finished = result, through, finished

    def due(self, now, game):
        """The next report, or None when the last one is still right."""
        playing = game is not None and self.plays(game.opened)
        through = min(self.end, max(self.start, boundary(now)))
        finished = (now >= self.end or self.end <= self.start) and not (self.pending or self.recover or playing)
        planned = self.result and self.result.get("end") == utc_iso(self.end)
        return (through, finished) if self.dirty or finished or self.through != through or not planned else None

    def state(self, now):
        if self.finished:
            result = self.result
            if result["interrupted"]:
                return "interrupted"
            if result["end"] == self.plan["start"]:
                return "cancelled"
            return "finished" if result["end"] == self.plan["end"] else "stopped"
        if now < self.start:
            return "scheduled"
        if now >= self.end:
            return "settling"
        return "stopping" if self.end < parse_utc(self.plan["end"]) else "running"

    def live(self, game):
        """This game, slot by slot. Pending money and unseen results are never shown as profit."""
        ticker = game.book.ticker if game and self.plays(game.opened) else None
        rows = []
        for slot in self.slots:
            broker = slot.broker
            held = sum((ep.committed_cash_usd - ep.realized_net_proceeds_usd for eid, ep in broker.episodes.items()
                        if broker.episode_meta[eid]["state"] == "open" and ep.ticker not in slot.unconfirmed), D(0))
            rows.append(dict(cash=str(broker.available_cash_usd), reserve=str(broker.reserved_cash_usd), held=str(max(D(0), held)),
                             state=slot.state if ticker else "waiting", failed=bool(ticker and id(slot) in game.failed),
                             event=slot.event(ticker) if ticker else None, seeing=slot.seeing if ticker and slot.last_seen == ticker else None))
        return dict(ticker=ticker, counts=bool(ticker and game.complete and not game.gaps), slots=rows)
