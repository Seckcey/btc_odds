"""Turns published numbers into what each page needs. No page here writes anything."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import secrets

from ..analysts.control import Control, ControlError
from ..analysts.routes import DAY, blind_day, overview as analyst_overview
from ..favorites.api import MINIMUM, MODES, overview as favorites_overview
from ..favorites.recipes import KEYS as FAVORITES, REASONS as FAVORITE_REASONS
from ..feed_quality import read_report
from ..lab_plan import ALL, PERIOD, RULES as FAIR_RULES, boundary
from ..lab_results import PENDING
from ..recipe_tests import plan as rules
from ..time_utils import parse_utc, utc_iso, utc_now
from ..value import words as value_words
from ..value.recipes import KEYS as VALUE
from . import words
from .data import FIRST, RUN, close_of, sum_net, ticker_for

PER_PAGE = 40
PERIODS = {"day": "Last 24 hours", "week": "Last 7 days", "all": "Since they started"}
SLOTS = ("settle", "no_stop", "later_hold", "hold")  # What a new test suggests, slot by slot.

class Views:
    def __init__(self, config, files, clock):
        self.config, self.files, self.clock = config, files, clock
        self.control, self.analysts_folder = Control(config.data_dir / "analysts-control", recover=True), config.data_dir / "analysts"

    # The game being played

    def marks(self, ticker, only=None):
        """What each running test bought in the game on the chart. For a moment after a game ends, the two can differ."""
        rows, online = self.files.tests()
        found = []
        for test in rows if online else []:
            if test["finished"] or not test.get("slots") or test.get("ticker") != ticker or (only and test["id"] != only):
                continue
            for i, (chosen, slot) in enumerate(zip(test["plan"]["slots"], test["slots"]), 1):
                e = slot.get("event") or {}
                if not e.get("filled") or not D(e.get("qty") or 0):
                    continue
                qty = words.number(e["qty"]).normalize()
                found.append(dict(at=int(parse_utc(e["filled"]).timestamp() * 1000), side=e["side"], recipe=words.name(chosen["key"]),
                                  text=f"Bought {qty:f} {words.side(e['side'])} at {words.cents(e['price'])}", test=test["id"], slot=i))
        return sorted(found, key=lambda m: m["at"])

    def live_game(self, since=0, only=None):
        data = self.files.game()
        market, quote = data["market"], data["quote"]
        fresh = bool(quote and data["now"] - quote["at"] <= 5000)  # The page checks this again on every redraw.
        price = data["price"] if data["price"] and data["now"] - data["price"]["at"] <= 10_000 else None
        return dict(online=data["online"], now=data["now"], market=market, price=price, fresh=fresh,
                    quote=quote if fresh else None, points=[p for p in data["points"] if p[0] > since],
                    marks=self.marks(market["ticker"], only if only and RUN.fullmatch(only) else None) if market else [],
                    ends=self.clock.time(utc_iso_ms(market["close"])) if market else None)

    def panel(self, only=None):
        return dict(game=self.live_game(0, only), watch=only)

    # My tests

    def describe(self, test):
        """One test as the list shows it. Slots keep their own money, so every line names its recipe."""
        plan, result, live = test["plan"], test["result"], test.get("slots")
        slots = []
        playing = bool(live) and not test["finished"]
        # Reports leave out money in open trades. Only the wallet knows it, so without one there is no balance to show.
        known = playing or test["finished"] or not result and test["state"] != "unopened"
        for i, chosen in enumerate(plan["slots"]):
            saved = result["slots"][i] if result else None
            now = live[i] if live else None
            facts = self.facts(test, i, saved, now.get("event") if now else None)
            slots.append(dict(
                chosen, name=words.name(chosen["key"]), net=facts["net"], left=D(now["cash"]) if playing else D(chosen["cash"]) + facts["net"] if known else None,
                saved=saved, now=now, facts=facts, sentence=self.sentence(test, chosen, now) if playing else None,
                waiting=D(now["held"]) + D(now["reserve"]) if now else D(0)))
        total = sum((s["net"] for s in slots), D(0))
        start = sum((D(s["cash"]) for s in plan["slots"]), D(0))
        return dict(id=test["id"], plan=plan, state=test["state"], label=words.STATES[test["state"]], finished=test["finished"], online=test["online"], stopped=bool(test.get("stop")), over=bool(test.get("free")),
                    again=all(s["key"] in rules.RECIPES for s in plan["slots"]),
                    title=" and ".join(s["name"] for s in slots) if len(slots) < 3 else f"{slots[0]['name']} and {len(slots) - 1} more",
                    slots=slots, net=total, start=start, left=sum((s["left"] for s in slots), D(0)) if known else None, result=result, end=test.get("end") or (result or {}).get("end") or plan["end"],
                    trades=sum(s["facts"]["finished"] for s in slots), games=(result or {}).get("played", 0),
                    waiting=sum((s["waiting"] for s in slots), D(0)))

    def facts(self, test, i, saved, e):
        """A slot's totals. The saved report catches up when a game ends, so this game's trade is added once until then."""
        saved = saved or {}
        got = {k: D(saved.get(k) or 0) for k in ("net", "tried", "qty", "fees", "drop", "locked")}
        got.update(wins=saved.get("wins", 0), finished=saved.get("finished", 0))
        paid = D(saved.get("price") or 0) * got["qty"]
        if e and e.get("at"):
            close = boundary(parse_utc(e["at"])) + PERIOD
            game = (self.files.read("recipe-tests/report", test["id"], f"games-{utc_iso(close)[:10]}.json") or {}).get(ticker_for(close))
            old = game["slots"][i] if game else None
            if old is None:
                got["tried"] += D(e["tried"])
                got["qty"] += D(e.get("qty") or 0)
                got["fees"] += D(e.get("fee") or 0)
                paid += D(e.get("price") or 0) * D(e.get("qty") or 0)
            if e["state"] == "closed" and (old is None or old["state"] in PENDING):
                got["net"] += D(e["net"])
                got["finished"] += 1
                got["wins"] += D(e["net"]) > 0
        return dict(got, price=paid / got["qty"] if got["qty"] else None)

    def sentence(self, test, chosen, now):
        if not test["online"]:
            return "Recipe tests stopped reporting. This is the last thing they said."
        if test["state"] == "scheduled":
            return f"Starts with the {self.clock.time(test['plan']['start'])} game."
        if test["state"] == "settling":
            return "The last game is over. Waiting for its result."
        e = now.get("event")
        if e is None:
            return "Waiting for the next game."
        if now.get("failed") and not e.get("at"):
            return "Something went wrong with this slot, so it is sitting this game out."
        if e.get("state") == "skip":
            return words.look(chosen["key"], now.get("seeing"), now=True)
        return words.event(chosen["key"], chosen["size"], e, live=True, cap=test["plan"]["cap"])

    def tests(self):
        rows, online = self.files.tests()
        shown = [self.describe(t) for t in rows]
        fair = self.fair_status()
        return dict(self.panel(), running=[t for t in shown if not t["finished"]], done=[t for t in shown if t["finished"]],
                    online=online, fair=fair if fair and not fair["finished"] else None, most=rules.MOST_TESTS)

    def fair_status(self):
        status = self.files.read("lab/status.json")
        if not status or not status.get("id"):
            return None
        plan = next((p for p in status.get("runs", []) if p["id"] == status["id"]), None) or self.files.read("lab", status["id"], "plan.json")
        scores = self.files.read("lab", status["id"], "scores.json")
        if not plan:
            return None
        mine = [scores["scores"][f"slot{i}"]["all"] for i in range(1, len(plan["slots"]) + 1)] if scores else []
        return dict(id=status["id"], finished=status["finished"], stopping=status.get("stopping"), plan=plan, online=self.files.fresh(status, 45),
                    net=sum_net(mine), locked=locked(mine),
                    rounds=scores["rounds"] if scores else 0, can_finish=status.get("can_finish"))

    def new_test(self, copy, recipe):
        plan = None
        if copy and RUN.fullmatch(copy):
            plan = self.files.read("recipe-tests/inbox", copy + ".json") or (self.files.read("recipe-tests/report", copy, "result.json") or {}).get("plan")
        chosen = [dict(s) for s in plan["slots"] if s["key"] in rules.RECIPES] if plan else []
        copied = bool(chosen)
        chosen = chosen or [dict(key=recipe if recipe in rules.RECIPES else SLOTS[0], cash="100.00", size=5)]
        amount = len(chosen)
        while len(chosen) < rules.MOST_SLOTS:
            chosen.append(dict(key=SLOTS[len(chosen)], cash="100.00", size=5))
        cap = plan["cap"] if copied else "6.00"
        days = plan["days"] if copied else 1
        first = self.preview(dict(slots=chosen[:amount], cap=cap, days=days))
        rows, online = self.files.tests()
        return dict(slots=chosen, amount=amount, cap=cap, days=days, copied=copied, recipes=list(rules.RECIPES), preview=first, key=secrets.token_hex(12),
                    online=online, full=sum(not t["free"] for t in rows) >= rules.MOST_TESTS, usable=self.usable())

    def usable(self):
        """How many recent games had clean prices from start to end."""
        day = self.windows()[1].get("day")
        return dict(counted=day["counted"], games=day["games"]) if day else None

    def windows(self):
        """The ranking report and its totals for each period. A report from before an update can still have another form."""
        data = self.files.read("recipe-tests/report/compare.json")
        data = data if data and "windows" in data else None
        return data, data["windows"] if data else {}

    def preview(self, data):
        """The same sums the test itself will do, in words."""
        rows = []
        for i, slot in enumerate(data["slots"], 1):
            p = rules.preview(slot["key"], slot["cash"], slot["size"], data["cap"])
            what = words.count(slot["size"], "contract")
            lead = f"{what} at {words.cents(p['price'])} cost{'s' if slot['size'] == 1 else ''} {words.money(p['tickets'])} plus {words.money(p['fee'])} in fees."
            if p["block"] == "cash":
                outcome = f"That needs {words.needed(p['need'])}, more than this slot's {words.money(slot['cash'])}. It would skip."
            elif p["block"] == "cap":
                outcome = f"That needs {words.needed(p['need'])}, over the {words.money(data['cap'])} game limit. It would skip."
            else:
                outcome = f"If it wins, you get {words.money(p['back'])} back and make {words.money(p['win'])}. If it loses, you lose {words.money(p['cost'])}."
            rows.append(dict(slot=i, title=f"If it buys at {words.cents(p['price'])}", lead=lead, outcome=outcome, skip=bool(p["block"]),
                             rule=words.rule(slot["key"]), cushion=f"It also sets aside {words.money(p['cushion'])} for rounding, like Live. You are not charged for it."))
        total = sum((D(s["cash"]) for s in data["slots"]), D(0))
        together = None
        if len(rows) > 1:
            together = f"Together the slots start with {words.money(total)}. " + (
                f"They share the {words.money(data['cap'])} game limit, so an early buy can leave no room for the next slot." if data["cap"] else "There is no shared game limit.")
        return dict(slots=rows, together=together)

    def test(self, key, page=1):
        rows, _ = self.files.tests()
        raw = next((t for t in rows if t["id"] == key), None)
        if raw is None:
            result = self.files.read("recipe-tests/report", key, "result.json")
            if not result or not result["finished"]:
                return None
            state = "interrupted" if result["interrupted"] else "cancelled" if result["end"] == result["plan"]["start"] else "finished" if result["end"] == result["plan"]["end"] else "stopped"
            raw = dict(id=key, plan=result["plan"], state=state, finished=True, slots=None, end=result["end"], online=False, result=result)
        test = self.describe(raw)
        games = self.files.games(key)
        pages = max(1, -(-len(games) // PER_PAGE))
        page = min(max(1, page), pages)
        listed = []
        for game in games[(page - 1) * PER_PAGE:page * PER_PAGE]:
            lines = [dict(name=words.name(s["key"]), text=words.event(s["key"], s["size"], e, cap=raw["plan"]["cap"]), net=e.get("net") if e["state"] == "closed" else None,
                          bought=D(e.get("qty") or 0) > 0) for s, e in zip(raw["plan"]["slots"], game["slots"])]
            listed.append(dict(ticker=game["ticker"], end=game["end"], issue=words.ISSUES.get(game["issue"]), lines=lines))
        for slot in test["slots"]:
            saved = slot["saved"]
            slot["skips"] = [(words.SKIPS[k], n) for k, n in sorted(saved["reasons"].items(), key=lambda x: -x[1]) if k in words.SKIPS] if saved else []
        issues = dict((test["result"] or {}).get("issues", {}), missed=(test["result"] or {}).get("missed", 0))
        return dict(self.panel(key if not test["finished"] else None), test=test, games=listed, page=page, pages=pages, total=len(games),
                    uncounted=sum(issues.values()), issues=[(words.ISSUES[k], n) for k, n in issues.items() if n and k in words.ISSUES])

    # Compare

    def compare(self, period):
        data, windows = self.windows()
        period = period if period in PERIODS else "day"
        window = windows.get(period)
        base = dict(periods=PERIODS, period=period, data=data, old=bool(data) and not self.files.fresh(data, 45 * 60), window=window, rows=[], headline=None)
        if not window:
            return base
        bar = data["bar"][period]
        rows = []
        for r in window["rows"]:
            rows.append(dict(r, name=words.name(r["key"]), ready=r["trades"] >= bar, net=D(r["net"])))
        rows.sort(key=lambda r: (not r["ready"], -r["net"], r["name"]))
        ready = [r for r in rows if r["ready"]]
        give_places(ready)
        when = {"day": "in the last 24 hours", "week": "in the last 7 days", "all": "since they started"}[period]
        if len(ready) < 2:
            headline = "Too early to compare"
            why = f"A recipe needs {bar} finished trades in games every recipe could see. {words.count(len(ready), 'recipe has', 'recipes have')} that many {when}."
        else:
            best = [r for r in ready if r["net"] == ready[0]["net"]]
            names = " and ".join(r["name"] for r in best) if len(best) < 3 else f"{best[0]['name']} and {len(best) - 1} others"
            top = ready[0]["net"]
            headline = f"{names} made the most, {words.money(top)}" if top > 0 else f"{names} broke even. No ranked recipe made money" if not top else f"No ranked recipe made money. {names} lost the least, {words.money(-top)}"
            why = f"After fees, {when}."
        return dict(base, rows=rows, headline=headline, why=why, bar=bar)

    def recipe(self, key):
        if key not in ALL:
            return None
        account = None
        for name in (FIRST, "comparisons/results.json"):
            report = self.files.read(name)
            account = account or next((dict(r, as_of=report["as_of"]) for r in (report or {}).get("accounts", []) if r["key"] == key), None)
        standing = []
        for period, window in self.windows()[1].items():
            row = next((r for r in (window or {}).get("rows", []) if r["key"] == key), None)
            if row and period in PERIODS:
                standing.append(dict(row, label=PERIODS[period], counted=window["counted"], games=window["games"]))
        return dict(key=key, name=words.name(key), rule=words.rule(key), account=account, standing=standing)

    # Fair tests

    def fair(self, run, period, detail):
        status = self.files.read("lab/status.json") or {}
        runs = status.get("runs", [])
        current = self.fair_status()
        known = {p["id"] for p in runs}
        # A test that was just started has nothing to show yet. Say that, and never show another test in its place.
        if run not in known and run != (self.files.read("lab-inbox/plan.json") or {}).get("id"):
            run = None
        run = run or (status.get("id") if any(p["id"] == status.get("id") for p in runs) else None) or (runs[0]["id"] if runs else None)
        board = self.files.read("lab", run, "scores.json") if run else None
        online = self.files.fresh(status, 45) and status.get("rules") == FAIR_RULES
        base = dict(runs=[dict(id=p["id"], start=p["start"], title=f"{self.clock.day(p['start'])}, {words.count(p['days'], 'day')}, {words.name(p['challenger'])} against {words.name(p['baseline'])}") for p in runs],
                    run=run, waits=bool(run) and not board, online=online, current=current, board=board, recipes=list(rules.RECIPES), suggested=SLOTS,
                    opened=bool(period), ready=online and (not status.get("id") or status.get("finished")), periods=PERIODS)
        if not board:
            return base
        plan, finished = board["plan"], board["finished"]
        period = period if period in PERIODS else "week" if board["rounds"] >= 672 else "day" if board["rounds"] >= 96 else "all"
        listed = [r["key"] for r in board["catalog"] if r["key"] in ALL]  # An old test can hold recipes that are gone.
        rows = []
        for key in listed:
            s = board["scores"][key][period]
            rows.append(dict(key=key, name=words.name(key), net=D(s["net"]), locked=D(s["locked"]), trades=s["trades"], wins=s["wins"], drop=s["drop"], known=s["known"], rounds=s["rounds"],
                             status=self.fair_bar(s, period, finished)))
        rows.sort(key=lambda r: (r["status"] != "ready", -r["net"], r["name"]))
        give_places([r for r in rows if r["status"] == "ready"])
        slots = []
        for i, slot in enumerate(plan["slots"], 1):
            s = board["scores"][f"slot{i}"]["all"]
            slots.append(dict(slot, index=i, name=words.name(slot["key"]), stats=s, solo=board["scores"][slot["key"]]["all"]["net"],
                              skips=[(words.SKIPS[k], n) for k, n in s["states"].items() if k in ("cap", "opposite", "cash", "busy")]))
        story = None
        if detail in listed or (detail or "").startswith("slot") and detail in board["scores"]:
            key = plan["slots"][int(detail[4:]) - 1]["key"] if detail.startswith("slot") else detail
            size = plan["slots"][int(detail[4:]) - 1]["size"] if detail.startswith("slot") else plan["size"]
            rounds = self.files.read("lab", run, detail + ".json") or {}
            newest = sorted(rounds.items(), key=lambda x: x[1]["end"], reverse=True)[:PER_PAGE]
            story = dict(key=detail, name=words.name(key), rule=words.rule(key), total=len(rounds), rounds=[
                dict(ticker=t, end=e["end"], text=words.event(key, size, e, cap=plan["cap"]), net=e.get("net") if e["state"] == "closed" else None,
                     gap=e.get("gap") or e.get("unknown")) for t, e in newest])
        return dict(base, plan=plan, period=period, rows=rows, slots=slots, verdict=self.verdict(board), story=story, pairs=[dict(p, **{k: f"Slot {p[k][4:]}, {slots[int(p[k][4:]) - 1]['name']}" for k in "ab"}) for p in board["pairs"]],
                    shared=sum_net([s["stats"] for s in slots]), locked=locked([s["stats"] for s in slots]), waiting=any(s["stats"]["pending"] for s in slots), pending=PENDING)

    @staticmethod
    def fair_bar(s, period, finished):
        """When a row may be ranked. The same bar the Fair test has always used."""
        day = period == "day" or (finished and s["rounds"] < 672)
        if s["rounds"] < (96 if day else 672):
            return "early"
        if s["known"] < s["rounds"] * .9:
            return "missing"
        return "ready" if s["clean_trades"] >= (10 if day else 50) else "few"

    @staticmethod
    def verdict(b):
        """Rules for calling a winner. Fixed before any test began, and unchanged here."""
        p, c = b["plan"], b["challenge"]
        early = parse_utc(b["actual_end"]) < parse_utc(p["end"])
        known, both = c.get("known", 0), c.get("both", 0)
        one, two = words.name(p["challenger"]), words.name(p["baseline"])
        enough = (b["finished"] and not b.get("interrupted") and not early and known and known >= b["rounds"] * .9 and p["days"] >= 7
                  and both + c.get("left", 0) >= 50 and both + c.get("right", 0) >= 50)
        delta = D(c["delta"])
        gap = f"{one} is {words.money(abs(delta))} {'ahead of' if delta > 0 else 'behind'} {two}" if delta else f"{one} and {two} are even"
        so_far = f"{gap} across {words.count(known, 'game')} both could see." if known else "No game has counted for both yet."
        if b.get("interrupted"):
            return dict(title="No winner. An app update ended this test", text=so_far)
        if b["actual_end"] == p["start"]:
            return dict(title="No winner. This test was cancelled before it began", text="")
        if p["days"] < 7:
            return dict(title="No winner. A test needs at least 7 days to call one", text=so_far)
        if early:
            return dict(title="No winner. This test " + ("ended early" if b["finished"] else "is ending early"), text=so_far)
        if not enough:
            return dict(title="No winner. There was not enough to go on" if b["finished"] else "No winner yet", text=so_far)
        if not delta:
            return dict(title="It's a tie", text=so_far)
        return dict(title=(one if delta > 0 else two) + " won this test", text=so_far)

    # Five-minute favorites, Cheap leaders and Buy now or wait

    def favorites(self, games):
        mode = "history" if games == "old" else "forward"
        data = favorites_overview(self.config.data_dir / "favorites", utc_now())
        report = data[mode]
        rows = []
        for r in (report or {}).get("recipes", []):
            rows.append(dict(r, net=D(r["net"]), ready=r["settled"] >= MINIMUM))
        rows.sort(key=lambda r: (not r["ready"], -r["net"], r["gap"], r["percent"]))
        kept = []
        if data["history"] and data["forward"]:
            past = {r["key"]: r for r in data["history"]["recipes"]}
            kept = [r["key"] for r in data["forward"]["recipes"] if r["settled"] >= MINIMUM and D(r["net"]) > 0
                    and past.get(r["key"], {}).get("settled", 0) >= MINIMUM and D(past[r["key"]]["net"]) > 0]
        best = rows[0] if rows and rows[0]["ready"] else None
        return dict(mode=mode, report=report, rows=rows, best=best, kept=kept, both=bool(data["history"] and data["forward"]), minimum=MINIMUM, reasons=FAVORITE_REASONS,
                    gaps=sorted({r["gap"] for r in rows}), shares=sorted({r["percent"] for r in rows}), grid={(r["gap"], r["percent"]): r for r in rows})

    def favorite(self, mode, key):
        if mode not in MODES or key not in FAVORITES:
            return None
        report = self.files.read("favorites", mode + ".json")
        row = next((r for r in (report or {}).get("recipes", []) if r["key"] == key), None)
        detail = self.files.read("favorites", mode, key + ".json")
        return dict(mode=mode, key=key, name=words.name(key), row=row, detail=detail, line=balance_line(detail), reasons=FAVORITE_REASONS)

    def value(self):
        report = self.files.read("value/results.json")
        rows = [dict(r, net=D(r["net"]), ready=r["settled"] >= MINIMUM) for r in (report or {}).get("recipes", [])]
        rows.sort(key=lambda r: (not r["ready"], -r["net"], r["name"]))
        online = self.files.fresh(report, 100)
        return dict(report=report, online=online, rows=rows, best=rows[0] if rows and rows[0]["ready"] else None, minimum=MINIMUM,
                    judged=report["coverage"]["minutes"] - sum(report["coverage"]["skipped"].values()) if report else 0,
                    now=self.value_now() if online else None, text=value_words)

    def value_now(self):
        """What the recipes made of the last minute of the game being played."""
        told = self.files.read("value/now.json")
        if not told or utc_now() >= parse_utc(told["close"]):
            return None
        facts = told["facts"]
        return dict(minute=told["minute"], reason=told["reason"], facts=facts, wants=[words.name(key) for key in told["wants"]],
                    reasons=[value_words.REASONS[k][0] for k in facts["reasons"]] if facts else [])

    def value_recipe(self, key):
        if key not in VALUE:
            return None
        row = next((r for r in (self.files.read("value/results.json") or {}).get("recipes", []) if r["key"] == key), None)
        detail = self.files.read("value/recipes", key + ".json")
        named = value_words.CHECKS if key in value_words.CHECKED else value_words.REASONS
        games = [dict(g, buys=[dict(
            b, price=(D(b["cost"]) - D(b["fees"])) / D(b["quantity"]), chance=100 * b["facts"]["chance"],
            seen=[named[k][0] for k in b["facts"]["checks" if named is value_words.CHECKS else "reasons"]]) for b in g["buys"]])
            for g in (detail or {}).get("rows", [])[:PER_PAGE]]
        return dict(key=key, name=words.name(key), row=row, detail=detail, games=games, line=balance_line(detail), checked=named is value_words.CHECKS,
                    text=value_words)

    def wait(self):
        data = self.files.read("maker/results.json")
        total = (data or {}).get("totals") or {}
        headline = None
        if total.get("compared"):
            delta = D(total["delta"])
            headline = f"Waiting is {words.money(delta)} ahead" if delta > 0 else f"Buying now is {words.money(-delta)} ahead" if delta < 0 else "It's even so far"
        return dict(data=data, total=total, headline=headline, old=bool(data) and not self.files.fresh(data, 90, "as_of"))

    # Games

    def failed(self):
        return read_report(self.config.data_dir / "discovery" / "rounds.json")

    def games(self):
        report = self.failed()
        rows = [dict(r, ticker=ticker_for(parse_utc(r["close"])), why=why_failed(r, report.get("limit", 5))) for r in report.get("rounds", [])]
        played = {}
        now = utc_now()
        today = self.clock.local(now).date()
        for test in self.files.tests()[0]:
            for day in (now, now - timedelta(days=1)):  # The files change at midnight UTC. The page's day is the owner's.
                for game in self.files.games(test["id"], utc_iso(day)[:10]):
                    if self.clock.local(game["end"]).date() == today:
                        played.setdefault(game["ticker"], game["end"])
        recent = sorted(played.items(), key=lambda x: x[1], reverse=True)[:8]
        return dict(report=report, rows=rows, recent=recent)

    def one_game(self, ticker):
        close = close_of(ticker)
        if not close:
            return None
        if boundary(close) != close:
            return None
        report = self.failed()
        failed = next((r for r in report.get("rounds", []) if parse_utc(r["close"]) == close), None)
        checked = report.get("state") == "ready" and parse_utc(report["start"]) < close <= parse_utc(report["end"])
        played = []
        for test in self.files.tests()[0]:
            saved = (self.files.read("recipe-tests/report", test["id"], f"games-{utc_iso(close)[:10]}.json") or {}).get(ticker)
            if saved:
                played.append(dict(id=test["id"], title=self.describe(test)["title"], start=test["plan"]["start"], issue=words.ISSUES.get(saved["issue"]), lines=[
                    dict(name=words.name(s["key"]), text=words.event(s["key"], s["size"], e, cap=test["plan"]["cap"]), net=e.get("net") if e["state"] == "closed" else None)
                    for s, e in zip(test["plan"]["slots"], saved["slots"])]))
        return dict(ticker=ticker, opened=close - PERIOD, close=close, over=utc_now() >= close, checked=checked,
                    failed=dict(failed, why=why_failed(failed, report["limit"]), notes=[reader_note(x, report["limit"]) for x in failed["readers"]]) if failed else None, played=played)

    # Research

    def analysts(self):
        if not self.config.auth_enabled:
            return None
        try:
            return analyst_overview(self.control, self.analysts_folder)
        except ControlError:
            return None

    def research(self, args):
        brief = self.files.read("discovery/brief.json")
        research = (brief or {}).get("research")
        study = None
        if research:
            forward, held = research.get("forward_results"), research.get("holdout_results")
            study = dict(research, forward_at=research.get("forward"), forward=forward, held=held, slots=[(words.name(k), n) for k, n in (research.get("plan") or {}).get("slots", [])],
                         done=[dict(old, slots=[(words.name(k), n) for k, n in old["plan"]["slots"]]) for old in research.get("completed", [])])
        analysts = self.analysts()
        days = (analysts or {}).get("days") or []
        day = args.get("day") if any(d["day"] == args.get("day") for d in days) else days[0]["day"] if days else None
        report = None
        if day and DAY.fullmatch(day):
            saved = self.files.read("analysts", f"day-{day}.json")
            try:
                report = blind_day(saved, *self.control.feedback()[1:]) if saved else None
            except (ControlError, KeyError, TypeError):
                report = None
        pair = None
        scores = (analysts or {}).get("scores")
        names = {m["id"]: m["name"] for m in (analysts or {}).get("models", [])}
        chosen = [args.get("first"), args.get("second")]
        if scores and len(names) > 1:
            ids = list(names)
            chosen = [chosen[0] if chosen[0] in names else ids[0], chosen[1] if chosen[1] in names else ids[1]]
            pair = next((p for p in scores["pairs"] if chosen[0] in p["models"] and chosen[1] in p["models"]), None) if chosen[0] != chosen[1] else None
        return dict(brief=brief, study=study, old=bool(brief) and not self.files.fresh(brief, 100), analysts=analysts, days=days, day=day, report=report,
                    pair=pair, chosen=chosen, names=names)

    # Settings

    def settings(self):
        analysts = self.analysts()
        money = None
        if analysts:
            on = [m for m in analysts["models"] if m["on"]]
            money = dict(on=len(on), estimate=total(on, "estimate"), spent=total(analysts["models"], "spent"), open=sum(m["unpriced"] or 0 for m in analysts["models"]),
                         held=total(analysts["models"], "reserved"))
        return dict(analysts=analysts, money=money, health=self.health())

    def health(self):
        """Each part on its own line, so a working website never hides a stopped recorder."""
        game = self.files.read("recipe-tests/report/game.json")
        watching = self.files.fresh(game, 10)
        last = ((game or {}).get("recorder") or {}).get("last")
        recorder_ok = bool(watching and game["recorder"]["ok"] and last and utc_now() - parse_utc(last) < timedelta(seconds=30))
        rows = [dict(name="Website", ok=True, text="Working. You are looking at it."),
                dict(name="Price recorder", ok=recorder_ok if watching else None,
                     text=f"Working. Last Bitcoin price {self.clock.ago(last)}." if recorder_ok else
                     "Unknown, because recipe tests are not reporting." if not watching else
                     f"No new Bitcoin price since {self.clock.full(last)}." if last else "Its data cannot be read right now.")]
        quote = (game or {}).get("quote") if watching else None
        rows.append(dict(name="Up and Down prices", ok=bool(quote and utc_now().timestamp() * 1000 - quote["at"] <= 5000) if watching else None,
                         text="Fresh." if quote and utc_now().timestamp() * 1000 - quote["at"] <= 5000 else "Paused. They show again here once they are fresh." if watching else "Unknown, because recipe tests are not reporting."))
        for title, path, key, limit in (("Recipe tests", "recipe-tests/report/status.json", "at", 45), ("First practice accounts", FIRST, "as_of", 45),
                                        ("Practice accounts", "comparisons/results.json", "as_of", 45), ("Fair test", "lab/status.json", "at", 45),
                                        ("Five-minute favorites", "favorites/forward.json", "at", 100), ("Cheap leaders", "value/results.json", "at", 100),
                                        ("Buy now or wait", "maker/results.json", "as_of", 90),
                                        ("Research", "discovery/brief.json", "at", 100), ("AI analysts", "analysts/index.json", "at", 100)):
            data = self.files.read(path)
            if path == FIRST and not watching:
                rows.append(dict(name=title, ok=None, text="Unknown, because recipe tests are not reporting."))
                continue
            ok = self.files.fresh(data, limit, key)
            if ok and data.get("unopened"):
                rows.append(dict(name=title, ok=False, text=f"{words.count(len(data['unopened']), 'saved test')} can't be opened. It keeps trying, and the other tests go on."))
                continue
            rows.append(dict(name=title, ok=ok, text="Working." if ok else f"Stopped reporting {self.clock.ago(data.get(key))}. Saved results still show." if data else "Has not reported yet."))
        rows.append(self.price_history())
        return rows

    def price_history(self):
        """This program can be installed later than the website, so a missing report is not a problem yet."""
        data = self.files.read("price-history/status.json")
        if not data:
            return dict(name="Price history", ok=None, text="It is not installed here, or it has not reported yet.")
        if not self.files.fresh(data, 120):
            return dict(name="Price history", ok=False, text=f"Stopped reporting {self.clock.ago(data.get('at'))}. Saved games stay.")
        saved, waiting = (data.get(k) if type(data.get(k)) is int else None for k in ("saved", "waiting"))
        state = data["state"].strip().rstrip(".") if isinstance(data.get("state"), str) else ""
        text = f"{state or 'Working'}."
        if saved is not None:
            text += f" {words.count(saved, 'game')} done" + ("" if waiting is None else f", {waiting:,} still waiting" if waiting else ", none waiting") + "."
        return dict(name="Price history", ok=True, text=text)


def balance_line(detail):
    """An account's money after each finished game, as a line for the page."""
    if not detail or not detail.get("curve"):
        return None
    values = [float(detail["start"])] + [float(p[1]) for p in detail["curve"]]
    low, high = min(values), max(values)
    room = (high - low) * .08 or 1
    return dict(points=" ".join(f"{600 * i / (len(values) - 1):.1f},{160 - 160 * (v - low + room) / (high - low + 2 * room):.1f}" for i, v in enumerate(values)),
                start=f"{160 - 160 * (values[0] - low + room) / (high - low + 2 * room):.1f}", low=low, high=high, last=values[-1])


def give_places(ready):
    """Same money, same place. One recipe alone has nobody to beat."""
    for i, r in enumerate(ready if len(ready) > 1 else []):
        r["place"] = ready[i - 1]["place"] if i and r["net"] == ready[i - 1]["net"] else i + 1


def locked(stats):
    """Money a Fair test spent on trades whose results never arrived. Its totals leave these out."""
    return sum((D(s["locked"]) for s in stats), D(0))


def total(models, key):
    known = [D(m[key]) for m in models if m[key] is not None]
    return dict(value=sum(known, D(0)), unknown=len(models) - len(known), any=bool(known) or not models)


def utc_iso_ms(stamp):
    return parse_utc(int(stamp))


def why_failed(r, limit):
    """The first reason a game cannot be used in studies."""
    if not r["market"]:
        return "No matching game was on record, so its prices could not be checked."
    issues = [i for one in r["readers"] for i in one["issues"]]
    if r["cause"] == "late_first_book":
        return f"Prices started late. The first one came {r['first_book']:.1f} seconds after the game opened."
    if r["cause"] in ("other_pause", "unknown"):
        return f"Prices stopped for {limit} seconds or more."
    if r["cause"] == "one_reader":
        return f"One of the two price readers missed {limit} seconds or more."
    if r["cause"] == "other_unmeasured":
        return f"One price reader missed {limit} seconds or more, and the other has no full record."
    if "missing" in issues:
        return "A price reader has no full record of this game."
    if "no_samples" in issues:
        return "No usable prices arrived."
    if "partial" in issues:
        return "A price reader started partway through the game."
    if "gap" in issues:
        return "Some price updates were lost."
    return "A price check failed."


def reader_note(one, limit):
    who = {"quiet": "First reader", "trials": "Second reader"}.get(one["reader"], "Reader")
    if not one["issues"]:
        return f"{who}: fine. Longest pause {one['pause']:.1f} seconds." if one["pause"] is not None else f"{who}: fine."
    facts = {"missing": "no full record", "no_samples": "no usable prices", "partial": "started partway through", "invalid_pause": "pauses not measured",
             "gap": words.count(one["gaps"] or 1, "break in the prices", "breaks in the prices"),
             "pause": f"longest pause {one['pause']:.1f} seconds, and the limit is under {limit}" if one["pause"] is not None else "a long pause"}
    return f"{who}: " + ", ".join(facts[i] for i in one["issues"] if i in facts) + "."
