"""Plain-language, read-only summaries of one consistent desk view."""

from decimal import Decimal

from kalshi_btc_lab.site import words
from kalshi_btc_lab.time_utils import parse_utc, resolve_timezone

from .ledger import REMOVED, purchases
from .recipes import PLAIN, POOR, RECIPES, SELLS, VALUE, dollars, percent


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


def pacific(value):
    """None for a damaged time, also for one at the very edge of the calendar."""
    when = parse_utc(value)
    try:
        return when.astimezone(PACIFIC) if when else None
    except OverflowError:
        return None


def clock(value, *, date=False):
    local = pacific(value)
    if not local:
        return "time unavailable"
    prefix = local.strftime("%b %d · ") if date else ""
    return prefix + local.strftime("%I:%M:%S %p %Z").lstrip("0")


def day(value):
    local = pacific(value)
    return local.strftime("%b %d") if local else "date unavailable"


def begun(value):
    """When a slot began to count, to the minute."""
    local = pacific(value)
    return f"{local:%b %d}, " + local.strftime("%I:%M %p").lstrip("0") if local else "a time that is unavailable"


def seconds(since, now):
    """None for a damaged time, so the page still opens with its stop buttons."""
    when = parse_utc(since)
    return (now - when).total_seconds() if when else None


def ago(bought, now):
    """When a slot last bought. A slot that runs for days without buying should stand out."""
    if not bought:
        return "No purchase yet."
    age = seconds(bought, now)
    if age is None:
        return "The time of its last purchase is unavailable."
    days = int(age // 86400)
    return f"Last bought {clock(bought, date=True)}" + (f", {days} day{'s' if days > 1 else ''} ago." if days > 0 else ".")


def stands(slot, pick):
    """What a slot does now, for its card. The pill, a warning or the open trade already says the rest."""
    if pick.get("waiting"):
        return pick["waiting"]
    status = slot["status"]
    if pick.get("side") and status in ("Holding to settlement.", "Watching for an exit."):
        return None
    if slot["pending"] and status.startswith(("Awaiting confirmation", "Waiting for confirmation", "Checking fills")):
        return None
    return None if slot["short"] or slot["halted"] or status.startswith(("Stopped", "Trading stopped")) else status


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


def wait(status):
    return status if status in PLAIN or status.startswith(CLEAR) else WAIT_MESSAGES.get(status, "No purchase in progress.")


def cannot(short):
    if not short["quantity"]:
        why = f"Not enough cash to buy even one contract. This slot has {left(short['have'])}."
        return why if not short["need"] else (
            f"{why} The recipe spends at most {percent(short['share'])} of that at a time, so it needs at least {dollars(short['need'], up=True)}.")
    n = short["quantity"]
    size = f"{n} contracts" if n > 1 else "1 contract"
    return (f"Not enough cash to buy. This slot has {dollars(short['have'])}. "
            f"One buy of {size} costs {dollars(short['need'], up=True)} or more.")


def left(cash):
    return dollars(max(cash, Decimal(0)))


def halt(event):
    """Why the desk stopped a slot that its owner had left running."""
    action = event["action"]
    if action == "Order rejected. Stopped.":
        return f"Kalshi didn’t accept an order ({event.get('code', 'no reason given')})."
    return {
        "Recipe removed. Stopped.": REMOVED,
        "Verified no purchase after settlement. Stopped.": "An order was never confirmed. Kalshi shows that it bought nothing.",
        "Verified settlement without a sale. Stopped.": "A sale was never confirmed. The trade waited for the result instead.",
    }.get(action, event.get("reason") or "It needs a check.")


def needs(view, picks, worker_ok, now, alerts=()):
    """Everything that waits for the owner, for the top of the page. A stop, limit or pause they chose is not on it."""
    found = [] if worker_ok else [dict(text="The order worker isn’t responding. Check your Kalshi portfolio.")]
    found += [dict(text=text) for text in alerts]
    short_of_cash = view["totals"]["running"] and view["left"] and view["left"]["amount"] < 0
    if short_of_cash:
        found.append(dict(text=f"The slots hold {dollars(-view['left']['amount'])} more than your Kalshi account. "
                               "Nothing is bought until that is fixed."))
    for s in view["slots"]:
        n, skipped = s["slot"], s["skipped"] or {}
        name, say = f"Slot {n}", []
        if s["halted"]:
            say.append(f"{name} stopped itself. {halt(s['halted'])}")
        if Decimal(s["cash"]) < 0:
            say.append(f"{name} was charged more than its cash. It buys nothing until that is covered.")
        elif s["short"]:
            has, need = s["short"]["have"], s["short"]["need"]
            say.append(f"{name} can’t buy. It has {left(has)} " + (f"and needs {dollars(need, up=True)}." if need else "left."))
        elif s["running"] and skipped.get("reason") in (POOR, "Not enough slot cash for this size."):
            say.append(f"{name} skipped its last chance. It didn’t have enough cash.")
        elif s["running"] and not short_of_cash and skipped.get("reason", "").startswith("Combined slot cash"):
            say.append(f"{name} skipped its last chance. Your Kalshi balance is lower than the cash of all slots together.")
        waits = seconds(s["pending_at"], now) if s["pending"] else 0
        over = seconds(s["position"].get("close"), now) if s["position"] else 0
        if picks.get(n, {}).get("unavailable") or over is None:
            say.append(f"{name} could not be verified. Check your Kalshi portfolio.")
        if waits is None or waits >= 60:
            say.append(f"{name} is waiting for Kalshi to confirm an order. Don’t repeat it.")
        if over and over >= 300:
            say.append(f"{name} is still waiting for a result five minutes after the round ended.")
        found += [dict(slot=n, text=text) for text in say]
    return found


def describe_pick(slot, history):
    """A sent order is not a purchase. A partial sale leaves only position.qty open."""
    key, pos = slot["recipe"], slot["position"]
    recent = [h for h in history if h.get("slot", 1) == slot["slot"] and h.get("recipe") == key]
    pick = dict(slot=slot["slot"], name=words.name(key), running=slot["running"])
    if not slot["running"]:
        pick["notice"] = "This slot stopped itself. Its card on the desk says why." if slot["halted"] else "Trading is stopped."
        pick["halted"] = bool(slot["halted"])
        # A stop the owner chose is no warning, unless a trade is still open without its automatic sale.
        pick["calm"] = not (slot["halted"] or pos or slot["pending"])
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
            if slot["short"]:
                pick["cannot"] = cannot(slot["short"])
            else:
                pick["waiting"] = wait(status)
                if slot["skipped"]:
                    pick["skipped"] = f"Skipped a chance {clock(slot['skipped']['at'], date=True)}. {wait(slot['skipped']['reason'])}"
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
