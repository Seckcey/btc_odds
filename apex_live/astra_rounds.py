"""Compare observed simulation rounds without inferring old balances from recent receipts."""

from datetime import datetime
from decimal import Decimal as D

from kalshi_btc_lab.time_utils import resolve_timezone
from .astra_watch import seconds, valid_quote
from kalshi_btc_lab.site import words

from .recipes import FAVORITES

ZONE = resolve_timezone("America/Los_Angeles")
DESK = "desk"


def book(view):
    """Only funded, active or unfinished slots. Cash already excludes reserved purchases."""
    return {str(s["slot"]): s for s in view["slots"]
            if s["funded"] or s["running"] or s["pending"] or s["position"]}


def amount(rows, key):
    return sum((D(s[key]) for s in rows), D(0))


def flat(rows):
    return all(not (s["pending"] or s["position"]) for s in rows)


def metrics(initial, current, settled, key, quote, history):
    def rows(slots):
        return list(slots.values()) if key == DESK else [slots[key]] if key in slots else []

    before, live = rows(initial), rows(current)
    final = rows(settled) if settled is not None else []
    # A different allocation, unresolved receipt or previous holding cannot be called a trading result.
    same = (set(initial) == set(current) and (settled is None or set(initial) == set(settled))) if key == DESK else bool(
        before and live and (settled is None or final))
    same = same and all(initial[k]["basis"] == v["basis"] and initial[k]["recipe"] == v["recipe"]
                        for items in (current, settled or {}) for k, v in items.items() if key in (DESK,k))
    opening = amount(before,"available") if before and flat(before) else None
    closed = bool(final and flat(final))
    end = amount(final,"available") if closed else None
    change = end - opening if closed and same and opening is not None else None
    if change is not None and change != amount(final,"net") - amount(before,"net"):
        change = None
    completed = amount(final,"trades") - amount(before,"trades") if change is not None else None
    state = ("No trades" if completed == 0 else "Settled") if change is not None else (
        "Open" if settled is None else "Waiting" if not closed else "Not comparable")
    result = {}
    def put(label, value, kind="money"):
        result[label] = [kind, str(value) if value is not None else None]

    put("Started with",opening)
    put("Ended with",end)
    put("Round gain / loss",change,"profit")
    fees = amount(final or live,"fees") - amount(before,"fees") if same else None
    put("Round fees",fees)
    put("Before fees",change + fees if change is not None and fees is not None else None,"profit")
    put("Assigned budget",amount(live,"budget"))
    put("Free cash",amount(live,"available"))
    risk, reserved = amount(live,"exposure"), amount(live,"reserved")
    put("At risk",risk)
    put("Pending buys",reserved)
    put("Risk + pending",risk+reserved)
    put("Closed profit",amount(final or live,"net"),"profit")
    put("Fees paid",amount(final or live,"fees"))
    wins, trades = amount(final or live,"wins"), amount(final or live,"trades")
    put("Finished trades",trades,"count")
    put("Wins",wins,"count")
    put("Losses or ties",trades-wins,"count")
    put("Win rate",100*wins/trades if trades else None,"rate")
    put("Running",sum(s["running"] for s in live),"count")
    put("Open trades",sum(bool(s["position"]) for s in live),"count")
    put("Pending orders",sum(s["pending"] for s in live),"count")
    put("Contracts held",sum((D(s["position"]["qty"]) for s in live if s["position"]),D(0)),"count")
    if key == DESK:
        for side, label in (("yes","Up"), ("no","Down")):
            picks = [s for s in live if (s["position"] or {}).get("side") == side or
                     (not s["position"] and s["pending_side"] == side and s["reserved"])]
            put(label + " exposure",amount(picks,"exposure")+amount(picks,"reserved"))
            put(label + " slots",len(picks),"count")
    elif live:
        s = live[0]
        pos = s["position"]
        put("Recipe",words.name(s["recipe"]),"text")
        put("Most per buy" if s["recipe"] in FAVORITES else "Size per buy",s["quantity"],"count")
        put("Pick",{"yes":"Up","no":"Down"}.get(pos["side"]) if pos else "None","text")
        trade = next((h for h in history if h.get("slot",1)==s["slot"] and h.get("ticker")==quote["ticker"]
                      and h.get("action")=="Bought"), None)
        put("Contracts bought",trade.get("qty") if trade else None,"count")
        put("Average buy",D(trade["gross"])*100/D(trade["qty"]) if trade and D(trade["qty"]) else None,"cents")
        put("Cost with fees",D(trade["gross"])+D(trade["fees"]) if trade else None)
        put("Order sent",seconds(pos["at"]) if pos else None,"clock")
        put("Confirmed",seconds(trade["time"]) if trade else None,"clock")
        put("Waiting to buy",s["pending_qty"] if s["pending"] and not pos else 0,"count")
        put("Waiting to sell",s["pending_qty"] if s["pending"] and pos else 0,"count")
    return dict(state=state,values=result)


def capture(start, live, market, now, *, settled=None, account_cash=None):
    """Start and pre-close samples are distinct from final balances after confirmed settlement."""
    m = market["market"]
    close = m["close"] // 1000
    if not m["open"] // 1000 <= now < close:
        raise ValueError("Snapshot is outside this round")
    initial, current = book(start), book(live)
    final = book(settled) if settled is not None else None
    scopes = {k: metrics(initial,current,final,k,m,live["history"]) for k in [DESK,*current]}
    desk = scopes[DESK]["values"]
    desk["Account cash"] = ["money", str(account_cash) if account_cash is not None else None]
    desk["Round limit"] = ["money",live["cap"]]
    price, asks = market.get("price") or {}, market.get("asks") or {}
    def fresh(src,key,age):
        x = src.get(key)
        return str(x) if valid_quote(x) and 0 <= now - (src.get("at") or 0)//1000 <= age else None
    btc = fresh(price,"value",4)
    target = str(m["target"]) if valid_quote(m.get("target")) else None
    gap = str(D(btc)-D(target)) if btc and target else None
    scopes["market"] = dict(state=scopes[DESK]["state"], values={
        "Bitcoin price":["money",btc], "Price to beat":["money",target],
        "Above / below":["profit",gap], "60s average":["money",fresh(price,"average",4)],
        "Up ask":["cents",fresh(asks,"yes",3)], "Down ask":["cents",fresh(asks,"no",3)],
        "Seconds left":["count",str(close-now)], "Last BTC update":["clock",str(price["at"]//1000) if btc else None],
    })
    return dict(close=close, sampled=now, scopes=scopes)


def format_value(kind, raw, *, diff=False):
    if raw is None:
        return "—"
    if kind == "text":
        return raw
    if kind == "clock":
        return datetime.fromtimestamp(int(raw),ZONE).strftime("%I:%M:%S %p")
    n = D(raw)
    prefix = "−" if n < 0 else "+" if n and (diff or kind=="profit") else ""
    x = abs(n)
    if kind in ("money","profit"):
        places = max(2,-x.normalize().as_tuple().exponent)
        return prefix + "$" + f"{x:,.{max(4,places) if places>2 else 2}f}"
    if kind == "rate":
        return prefix + f"{x:.1f}" + (" pts" if diff else "%")
    if kind == "cents":
        return prefix + f"{x:.3f}".rstrip("0").rstrip(".") + "¢"
    return prefix + f"{x.normalize():f}"


def round_summary(rounds):
    """Pass a few verified desk facts to local chat. No model receives these values."""
    current = rounds[-1]
    prior = next((r for r in reversed(rounds) if r["close"] == current["close"]-900),None)
    summary = {}
    for key,row in current["scopes"].items():
        if key=="market":
            continue
        previous = prior["scopes"].get(key) if prior else None
        def value(scope, name):
            return scope["values"][name][1] if scope else None
        summary[key] = dict(start=value(row,"Started with"), previous=value(previous,"Ended with"),
                            gain=value(previous,"Round gain / loss"),fees=value(previous,"Round fees"),
                            gross=value(previous,"Before fees"))
    return summary


def compare(rounds, end=0, scope=DESK):
    if not rounds:
        return None
    ordered = {r["close"]:r for r in rounds}
    current = ordered.get(end or max(ordered))
    if not current:
        return None
    previous = ordered.get(current["close"]-900)
    def label(t):
        return datetime.fromtimestamp(t,ZONE).strftime("%b %d · %I:%M %p %Z")
    def values(row,k):
        return row["scopes"].get(k,{}).get("values",{}) if row else {}
    def summary(row):
        if not row:
            return None
        data = values(row,DESK)
        return dict(state=row["scopes"][DESK]["state"], time=label(row["close"]),
                    start=format_value(*data["Started with"]),end=format_value(*data["Ended with"]),
                    gain=format_value(*data["Round gain / loss"]))
    old, new = values(previous,scope), values(current,scope)
    rows = []
    for key in dict.fromkeys([*new,*old]):
        kind, a = old.get(key,[None,None])
        kind, b = new.get(key,[kind,None])
        delta = "—"
        if a is not None and b is not None and kind not in ("clock","text"):
            delta = format_value(kind,D(b)-D(a),diff=True)
        rows.append([key,format_value(kind,a),format_value(kind,b),delta])
    keys = list(dict.fromkeys([*current["scopes"],*(previous["scopes"] if previous else {})]))
    return dict(rows=rows, selected=summary(current), prior=summary(previous), scope=scope,
                scopes={k:{DESK:"All recipes","market":"Bitcoin"}.get(k,"Slot "+k) for k in keys},
                ends={str(t):label(t) for t in sorted(ordered,reverse=True)},
                state=current["scopes"].get(scope,{}).get("state"),latest=current["close"]==max(ordered))
