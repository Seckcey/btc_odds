"""Plain-language, read-only summaries of one consistent desk view."""

from decimal import Decimal

from kalshi_btc_lab.site import words
from kalshi_btc_lab.time_utils import parse_utc, resolve_timezone

from .ledger import purchases
from .recipes import PLAIN, RECIPES, SELLS, VALUE


PACIFIC = resolve_timezone("America/Los_Angeles")
WAIT_MESSAGES = {
    "Watching for an entry.": "Waiting for a price that fits this recipe.",
    "Watching for a qualifying price.": "Waiting for a price that fits this recipe.",
    "Not enough slot cash for this size.": "This slot doesn’t have enough cash for that many contracts.",
    "Combined round limit reached.": "This purchase would go over the shared limit for this round.",
    "Opposite signal. This round already traded the other side.": "Skipped. Another pick used the other side this round.",
    "Combined slot cash exceeds available funds. Check balance.": "Check your balance. The slots need more cash than is available.",
    "Waiting for another order in this round.": "Waiting for another order in this round.",
    "This round is done. Waiting for the next one.": "Waiting for the next round.",
    "Connection interrupted. Waiting for Kalshi.": "Connection interrupted. Waiting for Kalshi.",
    "Waiting for a fresh price.": "Waiting for a fresh price.",
    "Not enough slot cash for one contract.": "This slot doesn’t have enough cash for one contract.",
}
# The recipes with a fixed moment already say what they are waiting for.
CLEAR = ("Waiting until five minutes", "Not ready when five", "No fresh Bitcoin", "The price to beat was", "Bitcoin was too close",
         "The five-minute moment", "Checking Bitcoin", "Waiting for enough", "No Bitcoin reading", "Kalshi shows another")


def clock(value, *, date=False):
    when = parse_utc(value)
    if not when:
        return "time unavailable"
    local = when.astimezone(PACIFIC)
    prefix = local.strftime("%b %d · ") if date else ""
    return prefix + local.strftime("%I:%M:%S %p %Z").lstrip("0")


def number(value):
    return format(Decimal(value).normalize(), "f")


def result(value):
    net = Decimal(value)
    if not net:
        return "Broke even"
    amount = f"${abs(net):,.2f}" if abs(net) >= Decimal(".01") else "under 1¢"
    return ("Made " if net > 0 else "Lost ") + amount


def plan(key, running, more=False):
    if key not in RECIPES:
        return "This recipe is no longer in the app. The trade waits for the final result."
    if key in SELLS:
        if not running:
            return "Automatic selling is off."
        return f"It tries to sell early for a {number(SELLS[key].target_roi * 100)}% profit after fees. It can sell for less."
    if running and more:
        return f"This recipe can buy up to {VALUE[key].buys} times in a round. Then it waits for the final result."
    return "This recipe waits for the final result."


def describe_pick(slot, history):
    """A sent order is not a purchase. A partial sale leaves only position.qty open."""
    key, pos = slot["recipe"], slot["position"]
    recent = [h for h in history if h.get("slot", 1) == slot["slot"] and h.get("recipe") == key]
    pick = dict(slot=slot["slot"], name=words.name(key), running=slot["running"])
    if not slot["running"]:
        pick["notice"] = (
            "Stopped for review. Check the activity log and Kalshi."
            if recent and recent[0]["action"] == "Stopped for review" else "Trading is stopped."
        )
    elif slot["exits_only"]:
        pick["notice"] = "Finishing this trade. No new purchases."
    if slot["pending"]:
        pick["order"] = dict(
            side=slot["pending_side"], quantity=number(slot["pending_qty"]),
            sent=clock(slot["pending_at"], date=True), selling=slot["selling"],
        )
    if pos:
        pick.update(
            side=pos["side"], quantity=number(pos["qty"]), ticker=pos["ticker"],
            sent=clock(pos["at"]), close=pos["close"], cost=pos["cost"],
        )
        begun = slot["round"] or {}
        buys = len(begun["buys"]) if begun.get("ticker") == pos["ticker"] else 1
        more = key in VALUE and buys < VALUE[key].buys and not slot["exits_only"]
        pick.update(buys=buys, plan=plan(key, slot["running"], more))
        if pos.get("exit_trigger") or Decimal(pos["proceeds"]) != 0:
            pick["remaining_risk"] = slot["exposure"]
        # History timestamps record confirmation by Apex. Position.at is the order time.
        try:
            buy = purchases(recent, slot["slot"], pos["ticker"], pos)
            if buy:
                price = buy["gross"] * 100 / buy["qty"]
                pick.update(confirmed=clock(buy["time"]), bought=number(buy["qty"]),
                            price=number(price.quantize(Decimal(".01"))))
        except (ArithmeticError, KeyError, TypeError, ValueError):
            pick["receipt_error"] = True
    elif not slot["pending"]:
        if slot["running"]:
            status = slot["status"]
            pick["waiting"] = (status if status in PLAIN or status.startswith(CLEAR)
                               else WAIT_MESSAGES.get(status, "No purchase in progress."))
        last = next((h for h in recent if h.get("net") is not None and h.get("ticker")), None)
        if last:
            buy = purchases(recent, slot["slot"], last["ticker"])
            # The result of several purchases names all contracts. The history may no longer show every one of them.
            pick["last"] = dict(
                side=last.get("side"), result=result(last["net"]), finished=clock(last["time"], date=True),
                bought=clock(buy["time"], date=True) if buy else None,
                quantity=number(last["qty"] if key in VALUE else buy["qty"]) if buy else None,
            )
        if recent and recent[0]["action"] == "No contracts filled":
            pick["missed"] = clock(recent[0]["time"], date=True)
    return pick


def recipe_picks(view):
    picks = {}
    for s in view["slots"]:
        if not (s["running"] or s["funded"] or s["position"] or s["pending"]):
            continue
        try:
            picks[s["slot"]] = describe_pick(s, view["history"])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            # A damaged or legacy receipt must not take the stop controls off the page.
            picks[s["slot"]] = dict(slot=s["slot"], name=words.name(s["recipe"]), unavailable=True)
    return picks
