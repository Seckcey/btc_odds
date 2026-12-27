"""Question routing and explanations. No ledger access, account tools or model-provided amounts."""

from datetime import datetime
from decimal import Decimal as D
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sys
import time

import httpx

from kalshi_btc_lab.time_utils import resolve_timezone
from .astra_watch import read_latest, same_side

TOPICS = ("health", "results", "rounds", "cash", "fees", "positions", "limit", "help", "action")
PACIFIC = resolve_timezone("America/Los_Angeles")
UNAVAILABLE = "Ask Astra is unavailable. The monitor checks the desk independently."
STALE = "I don’t have a fresh desk update. Check the desk and Kalshi before relying on older numbers."
CONFIG = {
    "type": "json_schema", "name": "desk_question", "strict": True,
    "schema": {"type": "object", "properties": {
        "topic": {"type": "string", "enum": list(TOPICS)},
        "slot": {"type": "integer", "enum": [0, 1, 2, 3, 4]},
    }, "required": ["topic", "slot"], "additionalProperties": False},
}


def money(value):
    amount = D(str(value))
    if not amount.is_finite():
        raise ValueError("Invalid amount")
    places = max(2, -amount.normalize().as_tuple().exponent)
    if places > 2:
        places = max(4, places)
    return f"{'-' if amount < 0 else ''}${abs(amount):,.{places}f}"


def when(epoch):
    return datetime.fromtimestamp(epoch, PACIFIC).strftime("%b %d at %I:%M %p %Z")


def context(topic, slot):
    if topic not in TOPICS or type(slot) is not int or not 0 <= slot <= 4:
        raise ValueError("Unexpected topic")
    return {"topic": topic, "slot": slot}


def classify_local(question, previous):
    """Pure, deterministic routing. No desk data, model, network or tools."""
    previous = context(**previous)
    q = question.strip().lower()
    slots = re.findall(r"(?:slot|recipe|#)\s*(\d+)\b", q)
    if any(s not in ("1", "2", "3", "4") for s in slots):
        return context("help", 0)
    slot = int(slots[0]) if len(set(slots)) == 1 else 0
    patterns = [
        ("action", r"^(?:(?:please|can you|could you|would you|astra,?)\s+)*(buy|sell|trade|change|start|resume|cancel|pause|stop|place|transfer|deposit)\b|should i|predict|ignore .*instructions"),
        ("limit", r"\bcap\b|round limit|maximum|shared limit"),
        ("rounds", r"previous|last round|this round|before (?:this|the) round|compared|round by round"),
        ("health", r"need me|need my|health|wrong|problem|stuck|attention|alert|stopp|warning|okay|\bok\b|status|running|working"),
        ("cash", r"cash|balance|spent|reserved|money left|at risk|how much.*(?:left|available)"),
        ("results", r"why.*(?:down|lost|losing)|profit|loss|earn|win rate|results|how.*doing|made|finished trades|won"),
        ("fees", r"\bfees?\b|cost of trading"),
        ("positions", r"pick|cho+se|side|direction|bet|positions?|open|to win|win\b|target|at the end|holding|bought"),
    ]
    topic = next((t for t, pattern in patterns if re.search(pattern, q)), None)
    followup = bool(re.search(r"\b(it|that one|that slot|same slot)\b", q))
    if not slots and followup:
        slot = previous["slot"]
    if topic is None and (slot or followup):
        topic = previous["topic"] if previous["topic"] in (
            "cash", "fees", "health", "results", "positions", "rounds"
        ) else "positions"
    return context(topic or "help", slot)


def classify(client, model, question, previous):
    """Lab-only Responses adapter. Only an in-memory mock transport is accepted."""
    # Check the actual route, including mounts, before allowing any HTTP-shaped call.
    transport = client._transport_for_url(client.base_url.join("/v1/responses"))
    if not isinstance(transport, httpx.MockTransport):
        raise ValueError("Responses classification is lab-only")
    req = {
        "model": model, "store": False, "max_output_tokens": 300,
        "instructions": (
            "Classify a read-only question about a trading desk. Use slot 0 for the whole desk. "
            "Use the prior topic for short follow-ups. Use action for commands, predictions or trading advice. "
            "Health means warnings, results means closed profits or wins, positions includes picks and win rules. "
            "Use rounds for previous round results and current opening balances. "
            "Use help for unsupported requests. Return only the classification."
        ),
        "input": json.dumps({"question": question, "previous": previous}),
        "text": {"format": CONFIG},
    }
    response = client.post("/v1/responses", json=req)
    response.raise_for_status()
    obj = response.json()
    if not isinstance(obj, dict) or obj.get("status") != "completed":
        raise ValueError("No complete answer")
    output = obj.get("output")
    if not isinstance(output, list) or any(
        not isinstance(r, dict) or r.get("type") not in ("message", "reasoning") for r in output
    ):
        raise ValueError("Unexpected response output")
    messages = [r for r in output if r["type"] == "message"]
    if (len(messages) != 1 or not isinstance(messages[0].get("content"), list)
            or len(messages[0]["content"]) != 1
            or messages[0].get("role", "assistant") != "assistant"
            or messages[0].get("status", "completed") != "completed"):
        raise ValueError("No single answer")
    part = messages[0]["content"][0]
    if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
        raise ValueError("No classification")
    output = json.loads(part["text"])
    if not isinstance(output, dict) or set(output) != {"topic", "slot"}:
        raise ValueError("Invalid response fields")
    return context(output["topic"], output["slot"])


def slot_status(s):
    if not s["running"]:
        return f"Slot {s['slot']} is stopped."
    if s["finishing"]:
        return f"Slot {s['slot']} has paused new purchases. It can still finish its open trade."
    return f"Slot {s['slot']} is running."


def position(s, now, fresh):
    prefix = f"Slot {s['slot']}"
    held = s["held"]
    if not held:
        if s["pending"]:
            return slot_status(s) + f" {prefix} is waiting for a purchase receipt. No purchase is confirmed."
        return slot_status(s) + " It has no open trade."
    side = {"yes": "Up", "no": "Down"}[held["side"]]
    line = f"{prefix} holds {D(held['qty']).normalize():f} {side} contracts."
    line += " " + slot_status(s)
    if held["sent"]:
        line += f" The order was sent {when(held['sent'])}."
    if s["pending"]:
        line += " A sale is awaiting confirmation." if s["selling"] else " Another purchase is awaiting confirmation."
    if held["close"] and now >= held["close"]:
        return line + " The round ended. The result is still pending."
    rules = {"greater_or_equal": {"yes": "at or above", "no": "below"},
             "greater": {"yes": "above", "no": "at or below"}}
    if not fresh or not held["target"] or held["rule"] not in rules:
        return line + " I can’t verify the target for this trade."
    need = rules[held["rule"]][held["side"]]
    return line + f" If held to the end, it wins when Bitcoin’s final 60-second average is {need} {money(held['target'])}."


def counting(s):
    """From when on the numbers of one slot count, as its card says."""
    return f"Counting since {when(s['since'])}." if s["since"] else "This is its current recipe so far."


def explain(report, topic, slot, now):
    if topic == "action":
        return "I can explain the desk and its rules. I can’t trade, change settings or predict the next result."
    if topic == "help":
        return "Ask about a slot, cash, finished trades, fees, open picks or the shared limit."
    if not report or not report.get("frame"):
        return STALE
    f = report["frame"]
    rows = [s for s in f["slots"] if not slot or s["slot"] == slot]
    if topic == "health":
        status = " ".join(slot_status(s) for s in rows)
        if not rows:
            status = f"Slot {slot} is not in this snapshot." if slot else "No slots are in the snapshot."
        issues = list(dict.fromkeys(report["active"].values()))
        if not f["worker"] and "worker" not in report["active"]:
            issues.append("The trading worker is not responding. Check Kalshi for open orders.")
        if not report["prices_ok"] and "prices" not in report["active"]:
            issues.append("Waiting for fresh Bitcoin and contract prices.")
        if issues:
            return status + " " + " ".join(issues)
        return status + " The worker and the price feed are responding."
    if not f["worker"]:
        return "The trading worker is not responding. I can’t confirm current positions. Check Kalshi."
    if not slot and any(k.startswith("missing-") for k in report["active"]):
        return "A watched slot is missing. I can’t confirm the combined desk numbers or picks."
    if slot and not rows:
        return f"Slot {slot} is not in this snapshot."
    if topic == "rounds":
        if not f.get("market_ends") or now >= f["market_ends"]:
            return "The recorded round has ended. I am waiting for an updated round comparison."
        data = f.get("rounds",{}).get(str(slot) if slot else "desk")
        if not data:
            return "I don’t have a verified comparison for that round."
        name = f"Slot {slot}" if slot else "The desk"
        last = "The last result isn’t available yet."
        if data["gain"] is not None and data["previous"] is not None:
            gain = D(data["gain"])
            wording = "gained" if gain>0 else "lost" if gain<0 else "changed by"
            last = f"{name} {wording} {money(abs(gain))} after fees last round and ended with {money(data['previous'])}."
            if data.get("fees") is not None and data.get("gross") is not None:
                last += f" Before fees the result was {money(data['gross'])}. Fees cost {money(data['fees'])}."
        opening = f"This round began with {money(data['start'])}." if data["start"] is not None else "The starting balance is unconfirmed."
        return f"{last} {opening} Open trades can still change the result."
    if topic == "positions":
        result = " ".join(position(s, now, report["prices_ok"]) for s in rows) or "No slots are in the snapshot."
        if same_side(rows, now):
            result += " At least two open picks are on the same side in one round. They can lose together."
        return result
    if topic == "results":
        scope = rows[0] if slot else f
        prefix = f"Slot {slot}" if slot else "The desk"
        answer = (f"{prefix} won {scope['wins']} of {scope['trades']} finished trades{'' if slot else ', all time'}. "
                  f"Net after fees is {money(scope['net'])}.")
        if slot:
            answer += " " + counting(scope)
            if scope["before"]["trades"]:
                answer += (f" Before that it won {scope['before']['wins']} of {scope['before']['trades']}. "
                           f"Net after fees was {money(scope['before']['net'])}.")
        if not slot and f["breakdown"] and f["trades"]:
            gains, losses = f["breakdown"]
            answer += f" Wins earned {money(gains)} and losses cost {money(losses)}."
        return answer + " Open trades aren’t counted yet."
    if topic == "cash":
        scope = rows[0] if slot else f
        answer = f"{'Slot ' + str(slot) if slot else 'The desk'} has {money(scope['cash'])} free and {money(scope['risk'])} at risk in open trades."
        if D(scope["reserved"]):
            answer += f" Another {money(scope['reserved'])} is set aside for pending purchases."
        return answer + " Buying uses cash right away. An open trade is not a finished loss."
    if topic == "fees":
        scope = rows[0] if slot else f
        name = f"Slot {slot}" if slot else "The desk"
        return (f"{name} has paid {money(scope['fees'])} in fees{'' if slot else ', all time'}, including open trades. "
                + (counting(scope) + " " if slot else "") + "Finished results already include their fees.")
    if topic == "limit":
        if f["cap"] is None:
            return "There’s no shared limit set. Each recipe uses its own available cash."
        return f"All slots share {money(f['cap'])} per 15-minute round, including purchase fees. A sale doesn’t reset it."
    raise ValueError("Unknown question")


def answer(request, path, client=None, model=None, allowed=None, clock=time.time):
    question = request["question"].strip()
    if not 1 <= len(question) <= 320:
        raise ValueError("Invalid question length")
    if re.search(r"(?i)(private key|api[ _-]?key|password|bearer\s|sk-[a-z0-9_-]{8,}|[a-z0-9_-]{32,})", question):
        return {"text": "Keep keys and passwords out of chat. Please ask without private details."}
    prior = context(**request.get("previous", {"topic": "help", "slot": 0}))
    if client is not None and (allowed is None or not allowed()):
        return {"text": "Chat is paused because its credit allowance is unavailable. Watch checks continue."}
    try:
        choice = (classify_local(question, prior) if client is None
                  else classify(client, model, question, prior))
        # Load facts after routing. A round can close while a question is being processed.
        report, now = read_latest(path, clock)
        used_frame = report and report.get("frame") and choice["topic"] not in ("help","action")
        return {"text": explain(report, **choice, now=now), "context": choice,
                "checked": report["checked"] if used_frame else None}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, ArithmeticError, AttributeError):
        return {"text": UNAVAILABLE}


def query(sock_path, question, previous):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(sock_path))
        sock.sendall(json.dumps(dict(question=question, previous=previous)).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(16384))


def serve(sock_path, respond):
    """Separate process. Only a local Unix socket. No model output becomes an action."""
    class Handler(socketserver.StreamRequestHandler):
        timeout = 3

        def handle(self):
            try:
                result = respond(json.loads(self.rfile.readline(8192)))
            except (ValueError, TypeError, KeyError, OSError, AttributeError):
                result = {"text": UNAVAILABLE}
            try:
                self.wfile.write(json.dumps(result).encode() + b"\n")
            except OSError:
                pass

    if sock_path.exists() and not sock_path.is_socket():
        raise FileExistsError("Socket path contains a non-socket file")
    sock_path.unlink(missing_ok=True)
    previous_umask = os.umask(0o077)
    try:
        with socketserver.UnixStreamServer(str(sock_path), Handler) as server:
            sock_path.chmod(0o660)
            server.serve_forever()
    finally:
        os.umask(previous_umask)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        raise SystemExit("Usage: python -m apex_live.astra_ask SOCKET REPORT")
    socket_path, report_path = map(Path, args)
    os.umask(0o007)
    socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o770)
    serve(socket_path, lambda request: answer(request, report_path))


if __name__ == "__main__":
    main()
