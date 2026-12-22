"""Plain-language, read-only summaries of one consistent desk view."""

from decimal import Decimal

from kalshi_btc_lab.site import words
from kalshi_btc_lab.time_utils import parse_utc, resolve_timezone

from .recipes import RECIPES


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
# The five-minute recipes already say what they are waiting for.
PLAIN = ("Waiting until five minutes", "Not ready when five", "No fresh Bitcoin", "The price to beat was", "Bitcoin was too close",
         "The five-minute moment", "Checking Bitcoin", "Waiting for enough", "No Bitcoin reading",
         "Not a standard", "The price to beat changed")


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


def plan(recipe, running):
    if not running:
        return "Automatic selling is off."
    if recipe.hold:
        return "This recipe waits for the final result."
    target = recipe.entry.target_roi
    if target is not None:
        return f"It tries to sell early for a {number(target * 100)}% profit after fees. It can sell for less."
    if not recipe.entry.close_buffer_seconds and recipe.entry.loss_stop_net_roi is not None:
        loss = number(-recipe.entry.loss_stop_net_roi * 100)
        return f"At a {loss}% loss it tries to sell. Otherwise it waits for the result. The loss can be larger."
    return "It can sell early. It makes money if the sale brings back more than it spent, after fees."


def describe_pick(slot, history):
    """A sent order is not a purchase. A partial sale leaves only position.qty open."""
    recipe = RECIPES[slot["recipe"]]
    pos = slot["position"]
    recent = [
        h for h in history
        if h.get("slot", 1) == slot["slot"] and h.get("recipe", "original") == recipe.key
    ]
    pick = dict(slot=slot["slot"], name=words.name(recipe.key), running=slot["running"])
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
            sent=clock(slot["pending_at"], date=True), selling=bool(pos),
        )
    if pos:
        pick.update(
            side=pos["side"], quantity=number(pos["qty"]), ticker=pos["ticker"],
            sent=clock(pos["at"]), close=pos["close"], cost=pos["cost"],
            plan=plan(recipe, slot["running"]),
        )
        if pos.get("exit_trigger") or Decimal(pos["proceeds"]) != 0:
            pick["remaining_risk"] = slot["exposure"]
        # History timestamps record confirmation by Apex. Position.at is the order time.
        buy = next((h for h in recent if h.get("ticker") == pos["ticker"] and h["action"] == "Bought"), None)
        if buy:
            try:
                price = Decimal(buy["gross"]) * 100 / Decimal(buy["qty"])
                pick.update(confirmed=clock(buy["time"]), bought=number(buy["qty"]),
                            price=number(price.quantize(Decimal(".01"))))
            except (ArithmeticError, KeyError, TypeError, ValueError):
                pick["receipt_error"] = True
    elif not slot["pending"]:
        if slot["running"]:
            status = slot["status"]
            pick["waiting"] = status if status.startswith(PLAIN) else WAIT_MESSAGES.get(status, "No purchase in progress.")
        last = next((h for h in recent if h.get("net") is not None and h.get("ticker")), None)
        if last:
            buy = next((h for h in recent if h.get("ticker") == last["ticker"] and h["action"] == "Bought"), None)
            pick["last"] = dict(
                side=last.get("side"), result=result(last["net"]), finished=clock(last["time"], date=True),
                bought=clock(buy["time"], date=True) if buy else None,
                quantity=number(buy["qty"]) if buy else None,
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
