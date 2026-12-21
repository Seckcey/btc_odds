"""One ledger, one frozen sheet per morning and at most one retry per analyst.

Only this process owns the ledger. Provider calls run in a small thread pool, but all
database work and all publication decisions stay on the main thread.

A batch freezes its sheet, the exact bytes of every request and the wording shown to the
owner. A later change to a switch, a setting or the code cancels waiting work. It never
alters a request, and it never rewrites an explanation that was already saved.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import hashlib
import json
import logging
import secrets
import sqlite3

from ..lab_plan import atomic
from ..time_utils import parse_utc, resolve_timezone, utc_iso, utc_now
from . import facts, findings, ideas, providers, scores
from .catalog import EXPECTATIONS, EXTRAS, FALSIFIERS, MECHANISMS, MODELS, NAMES, RETIRED, seat
from .control import ControlError
from .provision import WORKLOADS

LOG = logging.getLogger(__name__)
PACIFIC = resolve_timezone("America/Los_Angeles")
START_WINDOW = timedelta(minutes=30)  # Freeze inside this window or skip the day.
READER_GRACE = timedelta(minutes=10)
SETTLE = timedelta(seconds=60)  # Switches and keys arrive one by one. The first run waits until they stop changing.
DEADLINE = timedelta(minutes=30)
SEND_MARGIN = timedelta(seconds=5)
RETRY_SECONDS = 30
# The first run needs a sheet that outlasts one slow daily call, because the weekly request follows its reply.
FIRST_ROOM = timedelta(seconds=providers.MAX_SECONDS + 2 * RETRY_SECONDS)
HISTORY_DAYS = 90
QUEUE_LIMIT = 100
PRIVATE_DAYS = 14
TASKS = {"daily": findings, "ideas": ideas}
PROMPTS = {name: facts.digest([module.INSTRUCTIONS, facts.SCHEMA])[:12] for name, module in TASKS.items()}
OPEN = ("queued", "sending", "retry")
STATUS_TEXT = {
    "queued": "Queued", "sending": "Waiting for a reply", "retry": "One retry scheduled", "valid": "Valid",
    "invalid": "Rejected by checks", "failed": "Failed", "late": "Late", "skipped": "Skipped",
    "cancelled": "Cancelled", "setup": "Setup needed",
}
OFF = "Switched off or paused before publication"
CHANGED = "The prompt or settings changed after this batch was frozen"
MODE_CHANGED = "The private check setting changed after this batch was frozen"
IDEAS_OFF = "Weekly ideas were turned off"
TOO_OLD = "The fact sheet was too old before this request could be sent"
UNREADABLE = "The switches or settings could not be read in time"
KEY_GONE = "The provider credential became unavailable"
KEY_CHANGED = "The provider credential changed before this request was sent"
TERMS_CHANGED = "The rates, limits or accepted versions changed before this request was sent"
REPLACED = "A newer model replaced this one before the request could be sent"
OWN_LIMIT = "This analyst's monthly limit leaves too little room"
SHARED_LIMIT = "The combined monthly limit leaves too little room. The order of analysts rotates each run"
FIRST_RUN = "The first run starts about a minute after an analyst is on and its key is saved"
WAITING = facts.UNAVAILABLE | {
    "expiring": "The practice summary is about to expire. The first run waits for the next one"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches(
  id TEXT PRIMARY KEY, day TEXT NOT NULL, task TEXT NOT NULL, planned TEXT NOT NULL, created TEXT NOT NULL,
  deadline TEXT NOT NULL, expires TEXT, digest TEXT, sheet TEXT, view TEXT, known TEXT, reason TEXT,
  shadow INTEGER NOT NULL, prompt TEXT NOT NULL, UNIQUE(day,task));
CREATE TABLE IF NOT EXISTS jobs(
  key TEXT PRIMARY KEY, batch TEXT NOT NULL REFERENCES batches(id), model TEXT NOT NULL, ticket TEXT NOT NULL,
  label TEXT NOT NULL UNIQUE, turn INTEGER NOT NULL, request TEXT, config TEXT, status TEXT NOT NULL, reason TEXT,
  not_before TEXT, version TEXT, latency_ms INTEGER, audit TEXT, answer TEXT, brief TEXT, finished TEXT);
CREATE TABLE IF NOT EXISTS attempts(
  id INTEGER PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(key), number INTEGER NOT NULL, month TEXT NOT NULL,
  started TEXT NOT NULL, finished TEXT, outcome TEXT NOT NULL, http INTEGER, usage TEXT, cost TEXT,
  reserve TEXT NOT NULL, settings TEXT NOT NULL, UNIQUE(job,number));
CREATE TABLE IF NOT EXISTS proposals(
  id TEXT PRIMARY KEY, label TEXT NOT NULL UNIQUE, recipe TEXT NOT NULL, model TEXT NOT NULL, version TEXT NOT NULL,
  day TEXT NOT NULL, rank INTEGER NOT NULL, created TEXT NOT NULL, digest TEXT NOT NULL, plan TEXT NOT NULL,
  extra TEXT NOT NULL, mechanism TEXT NOT NULL, expectation TEXT NOT NULL, view TEXT NOT NULL, known TEXT);
CREATE TRIGGER IF NOT EXISTS batches_frozen BEFORE UPDATE ON batches BEGIN SELECT RAISE(ABORT,'frozen'); END;
CREATE TRIGGER IF NOT EXISTS batches_kept BEFORE DELETE ON batches BEGIN SELECT RAISE(ABORT,'frozen'); END;
CREATE TRIGGER IF NOT EXISTS proposals_frozen BEFORE UPDATE ON proposals BEGIN SELECT RAISE(ABORT,'frozen'); END;
CREATE TRIGGER IF NOT EXISTS proposals_kept BEFORE DELETE ON proposals BEGIN SELECT RAISE(ABORT,'frozen'); END;
"""
JOBS = ("SELECT j.*,b.task,b.day,b.deadline,b.expires,b.sheet,b.digest,b.known,b.shadow,b.prompt "
        "FROM jobs j JOIN batches b ON b.id=j.batch ")


def connect(path):
    db = sqlite3.connect(path, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute(f"PRAGMA max_page_count={400_000_000 // db.execute('PRAGMA page_size').fetchone()[0]}")
    db.executescript(SCHEMA)
    return db


def planned_at(day, provision):
    return datetime.combine(day, time(provision.hour, provision.minute), PACIFIC)


def request_body(task, sheet, model, rules):
    module = TASKS[task]
    return providers.body(model, module.INSTRUCTIONS, module.assignment(sheet), module.schema(sheet),
                          rules.max_output, rules.connections[model].reasoning)


def fingerprint(content):
    return hashlib.sha256(content).hexdigest()


def material(task, model, rules):
    """Identify the settings that make one analyst's results comparable from day to day."""
    return facts.digest([PROMPTS[task], model, rules.connections[model].reasoning, rules.max_output])[:12]


def obstacle(job, rules, state):
    """Return why a frozen request may no longer be sent or accepted.

    Pool threads call this too, so it reads only its arguments and never the ledger.
    Unreadable settings are not a change. The caller waits for them instead.
    """
    if state.ticket(job["model"]) != job["ticket"]:
        return OFF
    if rules.error:
        return None
    if bool(job["shadow"]) != rules.shadow:
        return MODE_CHANGED
    if job["task"] == "ideas" and not rules.weekly:
        return IDEAS_OFF
    if problem := rules.connections[job["model"]].problem:
        return problem
    # The short prompt check comes first. A sheet from older code is never rebuilt by newer code.
    if (job["prompt"] != PROMPTS[job["task"]] or
            fingerprint(request_body(job["task"], json.loads(job["sheet"]), job["model"], rules)) != job["request"]):
        return CHANGED
    return None


class Engine:
    def __init__(self, home, source, control, provision, *, clock=utc_now, transport=None, pool=None):
        """`provision` is a callable so edited settings and rotated keys apply without a restart."""
        self.home, self.source, self.control, self.provision = home, source, control, provision
        self.clock, self.transport = clock, transport
        self.pool = pool or ThreadPoolExecutor(max_workers=len(MODELS), thread_name_prefix="analyst")
        for name in ("state", "report"):
            (home / name).mkdir(exist_ok=True)
        self.db = connect(home / "state" / "analysts.db")
        self.inflight = {}
        self.waiting = None  # (day, reason) while a snapshot is not yet acceptable
        self.arming = None  # (what the first run would use, since when) before any batch exists
        self.pending = None  # Since when the first run has had a usable summary that waits for the readers
        self.index = {}
        self.written = {}  # Digest of each day file written since this start
        self.listed = set()  # Day files the last index offered
        self.unsettled = set()  # Days that still had open jobs when last published
        self._recover()

    def close(self):
        self.db.close()

    def _recover(self):
        """A request that was in flight at a stop is ambiguous. Keep its reserve and never resend it.

        Waiting work of a retired model ends here too, before any switch or setting is read. Its
        successor joins the next batch and never takes over a request. An ID this code does not know
        was not replaced, so its work is left to the ordinary checks.
        """
        now, replaced = utc_iso(self.clock()), [m for m in RETIRED if m not in MODELS]
        with self.db:
            self.db.execute("UPDATE attempts SET outcome='unknown',finished=? WHERE outcome='sending'", (now,))
            self.db.execute("UPDATE jobs SET status='failed',finished=?,reason=? WHERE status='sending'",
                            (now, "The worker stopped before the reply was accepted. The request was not sent again"))
            self.db.execute("UPDATE jobs SET status='cancelled',finished=?,reason=? WHERE status IN('queued','retry') "
                            f"AND model IN({','.join('?' * len(replaced))})", (now, REPLACED, *replaced))

    def step(self):
        """Run one pass and return the number of seconds to wait before the next."""
        rules = self.provision()
        self._collect()
        try:
            # Read everything the report needs first, so damage found here stops the pass before any request.
            state, feedback = self.control.state(), self.control.feedback()
            self._cancel(rules, state)
            self._schedule(self.clock(), rules, state)
            self._dispatch(rules)
            self._collect()
            self._publish(rules, state, feedback)
        except ControlError:
            # Without readable switches nothing may be sent or published. A first run settles again afterwards.
            self.arming = None
            self.index.update(at=utc_iso(self.clock()), state="The switches could not be read. No new requests are being sent")
            atomic(self.home / "report" / "index.json", self.index)
        return 2 if self.inflight or self._open_jobs() else 15

    def _open_jobs(self):
        return self.db.execute(f"SELECT count(*) FROM jobs WHERE status IN{OPEN}").fetchone()[0]

    def _finish(self, key, status, reason=None, **values):
        columns = dict(values, status=status, reason=reason, finished=utc_iso(self.clock()))
        with self.db:
            self.db.execute(f"UPDATE jobs SET {','.join(c + '=?' for c in columns)} WHERE key=?", (*columns.values(), key))

    # --- Schedule ------------------------------------------------------------

    def _schedule(self, now, rules, state):
        if rules.error:
            # The placeholder hour is not the operator's schedule. It must not pick a first day, freeze a
            # sheet or use up a morning. Once settings are readable, the real schedule settles missed days.
            self.waiting = self.arming = None  # A first run settles again, because nobody watched the summary meanwhile.
            return
        today = now.astimezone(PACIFIC).date()
        last = self.db.execute("SELECT max(day) FROM batches").fetchone()[0]
        if not last and rules.first:
            self._first(now, rules, state)
            return
        first = self.db.execute("SELECT value FROM meta WHERE key='first_day'").fetchone()
        if last:
            day = date.fromisoformat(last) + timedelta(days=1)
        elif first:
            day = date.fromisoformat(first[0])
        else:
            # Installing after today's start time never triggers a catch-up run.
            day = today if now <= planned_at(today, rules) else today + timedelta(days=1)
            with self.db:
                self.db.execute("INSERT INTO meta VALUES('first_day',?)", (day.isoformat(),))
        day = max(day, today - timedelta(days=HISTORY_DAYS))
        while day <= today:
            planned = planned_at(day, rules)
            if now < planned:
                return
            if now >= planned + START_WINDOW:
                reason = self.waiting[1] if self.waiting and self.waiting[0] == day else "offline"
                self._create(day, planned, now, rules, state, None, reason, {})
            elif not self._open(day, planned, now, rules, state):
                return
            self.waiting = None
            day += timedelta(days=1)

    def _open(self, day, planned, now, rules, state):
        """Freeze a batch from the current summary. Return False while none is acceptable."""
        try:
            summary = facts.load(self.source)
            if facts.awaiting_readers(summary) and now < planned + READER_GRACE:
                raise facts.Unavailable("readers")
            sheet = facts.freeze(summary, now, self._previous_sheet())
        except facts.Unavailable as exc:
            self.waiting = day, exc.reason
            return False
        self._create(day, planned, now, rules, state, sheet, None, facts.known_plans(summary, ideas.identify))
        self.waiting = None
        return True

    def _first(self, now, rules, state):
        """Start the one early batch of a ledger that has never had any, at the real current time.

        Nothing is recorded while this waits, so no morning is skipped or made up later. The batch
        takes today's place in the ledger. That is why neither 7:05 nor a restart can repeat it, and
        why a sheet that would expire before its requests can leave must not use that place up.

        There is no planned time to measure the readers' grace from. It starts with the first usable
        summary that still waits for them, and newer summaries of that kind do not extend it.
        """
        self.waiting, moment = None, utc_iso(now)
        ready = tuple(m for m in MODELS if state.ticket(m, moment) is not None and not rules.problem(m))
        seen = state.revision, ready
        if not self.arming or self.arming[0] != seen or now < self.arming[1]:
            self.arming, self.pending = (seen, now), None
        if not ready:
            return
        try:
            summary = facts.load(self.source)
            sheet = facts.freeze(summary, now)
            if facts.expires(sheet) - now < FIRST_ROOM:
                raise facts.Unavailable("expiring")
        except facts.Unavailable as exc:
            # Without a day, this can never become the reason for a skipped morning.
            self.waiting, self.pending = (None, exc.reason), None
            return
        if facts.awaiting_readers(summary):
            self.pending = min(self.pending or now, now)  # A clock that steps back must not lengthen the wait.
            if now < self.pending + READER_GRACE:
                self.waiting = None, "readers"
                return
        else:
            self.pending = None
        if now >= self.arming[1] + SETTLE:
            self._create(now.astimezone(PACIFIC).date(), now, now, rules, state, sheet, None,
                         facts.known_plans(summary, ideas.identify))

    def _previous_sheet(self):
        row = self.db.execute("SELECT sheet FROM batches WHERE task='daily' AND sheet IS NOT NULL ORDER BY day DESC LIMIT 1").fetchone()
        sheet = json.loads(row[0]) if row else None
        # Figures from another sheet format may not mean the same thing.
        return sheet if sheet and sheet["schema"] == facts.SCHEMA else None

    def _create(self, day, planned, now, rules, state, sheet, reason, known):
        """Freeze the batch and its members together. Later switch changes cannot add a member."""
        until = utc_iso(planned)
        tasks = ["daily"] + (["ideas"] if rules.weekly and not rules.shadow and day.weekday() == 0 else [])
        tickets = {m: t for m in MODELS if (t := state.ticket(m, until)) is not None}
        problems = {m: rules.problem(m) for m in tickets}
        ready = [m for m in tickets if not problems[m]]
        # A nearly used up combined limit must not favor the same analysts every time.
        turns = {m: (i - day.toordinal()) % len(ready) for i, m in enumerate(ready)}
        view = None
        if sheet:
            view = json.dumps(dict(
                cutoff=sheet["cutoff"], study=sheet["study"], compared_with=sheet["compared_with"],
                conclusion=findings.conclusion(sheet), facts=findings.fact_table(sheet),
                template=findings.explain(sheet, findings.template(sheet))))
        with self.db:
            for task in tasks:
                batch = f"{task}:{day}"
                row = dict(id=batch, day=day.isoformat(), task=task, planned=until, created=utc_iso(now),
                           deadline=utc_iso(now + DEADLINE), expires=utc_iso(facts.expires(sheet)) if sheet else None,
                           digest=facts.digest(sheet) if sheet else None, sheet=json.dumps(sheet) if sheet else None,
                           view=view, known=json.dumps(known), reason=reason, shadow=int(rules.shadow), prompt=PROMPTS[task])
                self._insert("batches", row)
                for model, ticket in tickets.items():
                    problem = problems[model]
                    status = "setup" if problem else "queued" if sheet else "skipped"
                    request = fingerprint(request_body(task, sheet, model, rules)) if status == "queued" else None
                    self._insert("jobs", dict(
                        key=f"{batch}|{model}", batch=batch, model=model, ticket=ticket, label=secrets.token_hex(8),
                        turn=turns.get(model, 0), request=request, config=None if problem else material(task, model, rules),
                        status=status, reason=problem or (facts.UNAVAILABLE[reason] if reason else None),
                        finished=None if status == "queued" else utc_iso(now)))

    def _insert(self, table, row):
        return self.db.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})",
                               tuple(row.values())).lastrowid

    # --- Dispatch ------------------------------------------------------------

    def _cancel(self, rules, state):
        for job in self.db.execute(JOBS + f"WHERE j.status IN{OPEN}").fetchall():
            if reason := obstacle(job, rules, state):
                self._finish(job["key"], "cancelled", reason)

    def _charges(self, month, model):
        """One analyst's attempts this month. Calls by a model it replaced still use up the same allowance."""
        ids = seat(model)
        return self.db.execute("SELECT j.model,a.cost,a.reserve FROM attempts a JOIN jobs j ON j.key=a.job "
                               f"WHERE a.month=? AND j.model IN({','.join('?' * len(ids))})", (month, *ids)).fetchall()

    def committed(self, month, model=None):
        """Known charges plus the full reserve for every request without a confirmed charge."""
        rows = self._charges(month, model) if model else self.db.execute("SELECT cost,reserve FROM attempts WHERE month=?", (month,))
        return sum((D(r["cost"] if r["cost"] is not None else r["reserve"]) for r in rows), D(0))

    def _held(self, month):
        """Reserves of calls still in flight. Most of this returns once their real charges are known."""
        rows = self.db.execute("SELECT reserve FROM attempts WHERE outcome='sending' AND month=?", (month,))
        return sum((D(r[0]) for r in rows), D(0))

    def _dispatch(self, rules):
        jobs = self.db.execute(JOBS + "WHERE j.status IN('queued','retry') ORDER BY b.day,b.task,j.turn,j.key").fetchall()
        for job in jobs:
            now, model = self.clock(), job["model"]
            if job["not_before"] and utc_iso(now) < job["not_before"]:
                continue
            deadline = parse_utc(job["deadline"])
            if now + SEND_MARGIN > min(deadline, parse_utc(job["expires"])):
                self._finish(job["key"], "late" if job["status"] == "retry" else "skipped", TOO_OLD)
                continue
            if rules.error or any(entry["job"]["model"] == model for entry in self.inflight.values()):
                continue
            key = rules.key(model)
            if reason := obstacle(job, rules, self.control.state()) or (None if key else KEY_GONE):
                self._finish(job["key"], "cancelled", reason)
                continue
            connection = rules.connections[model]
            content = request_body(job["task"], json.loads(job["sheet"]), model, rules)
            reserve = connection.reserve(len(content), rules.max_output)
            month = now.astimezone(PACIFIC).strftime("%Y-%m")
            if self.committed(month, model) + reserve > connection.limit:
                self._finish(job["key"], "skipped", OWN_LIMIT)
                continue
            total = self.committed(month) + reserve
            if total > rules.limit:
                if total - self._held(month) <= rules.limit:
                    break  # Replies in flight may free enough room. Keep the order and look again next pass.
                self._finish(job["key"], "skipped", SHARED_LIMIT)
                continue
            settings = dict(reasoning=connection.reasoning, max_output=rules.max_output, verified_on=connection.verified_on,
                            rates={k: str(v) for k, v in connection.rates.items()})
            with self.db:
                number = self.db.execute("SELECT count(*) FROM attempts WHERE job=?", (job["key"],)).fetchone()[0] + 1
                attempt = self._insert("attempts", dict(
                    job=job["key"], number=number, month=month, started=utc_iso(now), outcome="sending",
                    reserve=str(reserve), settings=json.dumps(settings)))
                self.db.execute("UPDATE jobs SET status='sending' WHERE key=?", (job["key"],))
            seconds = min(providers.MAX_SECONDS, (deadline - now).total_seconds())
            future = self.pool.submit(self._send, dict(job), key, content, connection, rules.limit, seconds)
            self.inflight[future] = dict(job=dict(job), attempt=attempt, number=number, connection=connection,
                                         charged=False, trouble=None)

    def _send(self, job, key, content, connection, limit, seconds):
        """Runs on a pool thread and marks the dispatch boundary.

        Everything the reserve relied on must still hold here. That covers the credential, the rates,
        both limits and the accepted versions. Any difference withholds the request and frees its
        reserve. The switches are read last, so a late switch off still wins. A change after this
        check cannot recall the request, and its answer is priced with the reserved rates.
        The credential is only compared in memory. No reason, ledger row or log line may contain it.
        """
        model = job["model"]
        try:
            rules = self.provision()
            current = rules.key(model)
            reason = rules.error or obstacle(job, rules, self.control.state())
            if not reason and current != key:
                reason = KEY_CHANGED if current else KEY_GONE
            if not reason and (rules.connections[model], rules.limit) != (connection, limit):
                reason = TERMS_CHANGED
            if not reason and self.clock() > parse_utc(job["expires"]):
                reason = TOO_OLD
        except ControlError:
            reason = UNREADABLE
        except Exception:  # noqa: BLE001 - An unexpected failure here must also mean that nothing is sent.
            reason = "The final check before sending did not finish"
        if reason:
            return providers.Reply("withheld", reason, free=True)
        return providers.send(model, key, content, accepted=connection.versions, seconds=seconds, transport=self.transport)

    # --- Replies -------------------------------------------------------------

    def _collect(self):
        """Record every charge at once. Accept an answer only with readable switches and settings."""
        done = [f for f in self.inflight if f.done()]
        if not done:
            return
        for future in done:
            self._saved(self._charge, self.inflight[future], future.result())
        try:
            state = self.control.state()
        except ControlError:
            state = None
        rules = self.provision()
        for future in done:
            entry = self.inflight[future]
            readable = state is not None and not rules.error
            if not readable and self.clock() < parse_utc(entry["job"]["deadline"]):
                continue  # The reply is already paid for. Hold it and try again on the next pass.
            if entry["charged"] and self._saved(self._settle, entry, future.result(), rules, state if readable else None):
                del self.inflight[future]  # Forget a reply only after the ledger has its charge and its outcome.

    def _saved(self, work, entry, *args):
        """Return whether one reply's ledger work finished. A failure holds that reply and no other.

        The next pass repeats the work from the reply in memory, so nothing is sent again. Repeating
        is safe because a charge is marked once saved and a settled job is left alone. An answer whose
        check keeps failing ends at the job's deadline, where it is no longer checked. While the ledger
        itself cannot be written nothing can end. The reply stays held, and an unsaved charge keeps its
        full reserve, until storage works again or a restart marks the request as ambiguous.
        """
        try:
            work(entry, *args)
        except Exception as exc:  # noqa: BLE001 - One reply must not stop the rest of the pass.
            name = type(exc).__name__
            if entry["trouble"] != name:
                # Log each kind of failure once per reply, and only its type.
                LOG.error("Analyst reply not saved yet (%s)", name)
                entry["trouble"] = name
            return False
        return True

    def _charge(self, entry, reply):
        """Always keep the charge, even when the answer can no longer be used."""
        if entry["charged"]:
            return
        cost = D(0) if reply.free else entry["connection"].cost(reply.usage)
        with self.db:
            self.db.execute("UPDATE attempts SET finished=?,outcome=?,http=?,usage=?,cost=? WHERE id=?", (
                utc_iso(self.clock()), reply.kind, reply.http, json.dumps(reply.usage) if reply.usage else None,
                None if cost is None else str(cost), entry["attempt"]))
        entry["charged"] = True

    def _settle(self, entry, reply, rules, state):
        now, key = self.clock(), entry["job"]["key"]
        job = self.db.execute(JOBS + "WHERE j.key=?", (key,)).fetchone()
        if job["status"] != "sending":
            return
        deadline = parse_utc(job["deadline"])
        if state is None:
            self._finish(key, "late", UNREADABLE)
            return
        if reason := obstacle(job, rules, state) or (reply.reason if reply.kind == "withheld" else None):
            self._finish(key, "cancelled", reason)
            return
        if reply.kind == "retry" and entry["number"] == 1:
            again = now + timedelta(seconds=max(RETRY_SECONDS, reply.retry_after or 0))
            if again + SEND_MARGIN < min(deadline, parse_utc(job["expires"])):
                with self.db:
                    self.db.execute("UPDATE jobs SET status='retry',reason=?,not_before=? WHERE key=?",
                                    (reply.reason, utc_iso(again), key))
                return
        common = dict(version=reply.version, latency_ms=reply.latency_ms)
        if reply.kind != "answer":
            self._finish(key, "failed", reply.reason, **common)
            return
        if now >= deadline:
            self._finish(key, "late", "The answer arrived after the deadline", **common)
            return
        sheet = json.loads(job["sheet"])
        try:
            answer, audit = TASKS[job["task"]].check(sheet, reply.text)
        except findings.Invalid as exc:
            reason = ". ".join(findings.PROBLEMS[p] for p in exc.audit["problems"])
            self._finish(key, "invalid", reason, audit=json.dumps(exc.audit), **common)
            return
        with self.db:
            if job["task"] == "ideas":
                self._draft(job, reply.version, answer, now)
            else:
                common.update(brief=json.dumps(findings.explain(sheet, answer)))
            self._finish(key, "valid", audit=json.dumps(audit), answer=json.dumps(answer), **common)

    def _draft(self, job, version, answer, now):
        """Freeze each idea with its wording. The random label sets a blind review order."""
        known = json.loads(job["known"])
        for rank, idea in enumerate(answer["ideas"], 1):
            view = dict(text=ideas.describe(idea["plan"]), extra=EXTRAS[idea["extra"]], mechanism=MECHANISMS[idea["mechanism"]],
                        expectation=EXPECTATIONS[idea["expectation"]], falsifier=FALSIFIERS[idea["expectation"]])
            self._insert("proposals", dict(
                id=f"{job['key']}|{rank}", label=secrets.token_hex(8), recipe=idea["recipe"], model=job["model"],
                version=version, day=job["day"], rank=rank, created=utc_iso(now), digest=job["digest"],
                plan=json.dumps(idea["plan"]), extra=idea["extra"], mechanism=idea["mechanism"],
                expectation=idea["expectation"], view=json.dumps(view), known=known.get(idea["recipe"])))

    # --- Reports -------------------------------------------------------------

    def _write(self, name, data):
        mark = facts.digest(data)
        if self.written.get(name) != mark:
            atomic(self.home / "report" / name, data)
            self.written[name] = mark

    def _day(self, batch):
        """One day's saved wording and answers. Private runs keep only their status."""
        jobs = self.db.execute("SELECT * FROM jobs WHERE batch=? ORDER BY label", (batch["id"],)).fetchall()
        entries = []
        for job in jobs:
            visible = job["status"] == "valid" and not batch["shadow"]
            entries.append(dict(
                model=job["model"], name=NAMES[job["model"]], version=job["version"], status=job["status"],
                state=STATUS_TEXT[job["status"]], reason=job["reason"], label=job["label"] if visible else None,
                brief=json.loads(job["brief"]) if visible else None))
        return dict(
            day=batch["day"], planned=batch["planned"], shadow=bool(batch["shadow"]), digest=batch["digest"],
            prompt=batch["prompt"], reason=facts.UNAVAILABLE[batch["reason"]] if batch["reason"] else None,
            pending=sum(job["status"] in OPEN for job in jobs), entries=entries,
            **(json.loads(batch["view"]) if batch["view"] else {}))

    def _write_days(self, batches):
        """Write new, recent and just finished days. Drop report copies that left the list."""
        recent = {b["day"] for b in batches[:2]} | self.unsettled
        for batch in batches:
            if batch["day"] in recent or f"day-{batch['day']}.json" not in self.written:
                self._write(f"day-{batch['day']}.json", self._day(batch))
        listed = {f"day-{b['day']}.json" for b in batches}
        if listed != self.listed:
            # The ledger keeps every day. Only the generated copies are bounded.
            for path in (self.home / "report").glob("day-*.json"):
                if path.name not in listed:
                    path.unlink(missing_ok=True)
                    self.written.pop(path.name, None)
            self.listed = listed

    def _rows(self, since):
        """Eligible daily jobs with their full cost, including failed attempts and retries."""
        rows = []
        for job in self.db.execute(JOBS + "WHERE b.task='daily' AND b.day>=? ORDER BY b.day", (since,)).fetchall():
            if job["status"] not in scores.ELIGIBLE:
                continue
            costs = [r[0] for r in self.db.execute("SELECT cost FROM attempts WHERE job=?", (job["key"],))]
            rows.append(dict(
                {k: job[k] for k in ("day", "model", "status", "latency_ms", "config", "version", "label")},
                audit=json.loads(job["audit"]) if job["audit"] else None,
                cost=sum((D(c) for c in costs if c is not None), D(0)), unpriced=costs.count(None)))
        return rows

    def _blind_days(self, ratings, reveals):
        """Published days whose authors the owner may not know yet."""
        days = {}
        for row in self.db.execute("SELECT b.day,j.status,j.label FROM jobs j JOIN batches b ON b.id=j.batch "
                                   "WHERE b.task='daily' AND b.shadow=0"):
            labels, pending = days.setdefault(row["day"], ([], []))
            if row["status"] == "valid":
                labels.append(row["label"])
            elif row["status"] in OPEN:
                pending.append(row["label"])
        return {day for day, (labels, pending) in days.items()
                if not scores.disclosed(day, labels, len(pending), ratings, reveals)}

    def _projection(self, rules, model, since):
        """Estimate 30 days of use. Return (dollars, basis).

        Real use replaces the illustration only with enough confirmed answers to the same task
        under the current settings. Refused and unconfirmed calls never lower the average.
        """
        connection, total, basis = rules.connections[model], D(0), "illustrative use"
        for task, load in WORKLOADS.items():
            if task == "ideas" and (rules.shadow or not rules.weekly):
                continue
            answered = self.db.execute(
                "SELECT a.usage FROM attempts a JOIN jobs j ON j.key=a.job JOIN batches b ON b.id=j.batch WHERE j.model=? "
                "AND b.task=? AND j.config=? AND a.started>=? AND a.outcome='answer' AND a.usage IS NOT NULL",
                (model, task, material(task, model, rules), since))
            # Price past use at today's rates, so an edited rate shows up at once.
            costs = [c for c in (connection.cost(json.loads(r[0])) for r in answered) if c is not None]
            real = len(costs) >= load.enough
            each = sum(costs, D(0)) / len(costs) if real else connection.cost(load.tokens)
            if each is None:
                return None, None
            total += each * load.calls
            if real and task == "daily":
                basis = "recent answers"
        return str(total.quantize(D(".01"))), basis

    def _account(self, rules, model, month, since):
        connection = rules.connections[model]
        month_rows = self._charges(month, model)
        earlier = {r["model"] for r in month_rows if r["model"] != model and (r["cost"] is None or D(r["cost"]))}
        estimate, basis = self._projection(rules, model, since)
        problem = rules.problem(model)
        last = self.db.execute("SELECT j.status,j.reason,j.version,b.day FROM jobs j JOIN batches b ON b.id=j.batch WHERE j.model=? "
                               f"AND b.task='daily' AND j.status NOT IN{OPEN} ORDER BY b.day DESC LIMIT 1", (model,)).fetchone()
        reached = self.db.execute("SELECT status FROM jobs WHERE model=? AND status IN('valid','invalid','failed') "
                                  "ORDER BY finished DESC LIMIT 1", (model,)).fetchone()
        status = ("Setup needed" if problem else "Unverified" if not reached else
                  "Check connection" if reached[0] == "failed" else "Connected")
        return dict(
            status=status, note=problem, verified_on=connection.verified_on,
            last=dict(day=last["day"], state=STATUS_TEXT[last["status"]], reason=last["reason"], version=last["version"]) if last else None,
            spent=str(sum((D(r["cost"]) for r in month_rows if r["cost"] is not None), D(0))),
            unpriced=sum(r["cost"] is None for r in month_rows),
            reserved=str(sum((D(r["reserve"]) for r in month_rows if r["cost"] is None), D(0))),
            earlier=[NAMES[m] for m in seat(model) if m in earlier],
            limit=str(connection.limit) if connection.limit else None, estimate=estimate, basis=basis)

    def _queue(self, proposals, reviews):
        """Group equal recipes and keep every proposer. Return (listed drafts, number left out)."""
        queue = {}
        for p in proposals:
            view = json.loads(p["view"])
            item = queue.setdefault(p["recipe"], dict(
                recipe=p["recipe"], text=view["text"], extra=view["extra"], known=p["known"], proposers=[]))
            item["known"] = item["known"] or p["known"]
            item["proposers"].append(dict(
                model=p["model"], name=NAMES[p["model"]], version=p["version"], day=p["day"], rank=p["rank"],
                created=p["created"], digest=p["digest"], mechanism=view["mechanism"],
                expectation=view["expectation"], falsifier=view["falsifier"]))
        newest = list(queue.values())[::-1]
        # Drafts that still wait for a decision keep their place first.
        ranked = sorted(newest, key=lambda item: item["recipe"] in reviews)
        kept = {item["recipe"] for item in ranked[:QUEUE_LIMIT]}
        return [item for item in newest if item["recipe"] in kept], len(newest) - len(kept)

    def _idea_run(self):
        """Count outcomes without names, because drafts are reviewed blind."""
        last = self.db.execute("SELECT id,day FROM batches WHERE task='ideas' ORDER BY day DESC LIMIT 1").fetchone()
        if not last:
            return None
        rows = self.db.execute("SELECT status,count(*) FROM jobs WHERE batch=? GROUP BY status", (last["id"],))
        return dict(day=last["day"], outcomes={STATUS_TEXT[status]: n for status, n in rows})

    def _publish(self, rules, state, feedback):
        now = self.clock()
        local = now.astimezone(PACIFIC)
        reviews, ratings, reveals = feedback
        since = (local.date() - timedelta(days=scores.WINDOW_DAYS - 1)).isoformat()
        batches = self.db.execute("SELECT * FROM batches WHERE task='daily' ORDER BY day DESC LIMIT ?", (HISTORY_DAYS,)).fetchall()
        counts = {}
        for row in self.db.execute("SELECT b.day,j.status FROM jobs j JOIN batches b ON b.id=j.batch WHERE b.task='daily'"):
            counts.setdefault(row["day"], Counter())[row["status"]] += 1
        self._write_days(batches)
        self.unsettled = {day for day, n in counts.items() if any(n[s] for s in OPEN)}
        proposals = [dict(p) for p in self.db.execute("SELECT * FROM proposals ORDER BY day,label").fetchall()]
        queue, left_out = self._queue(proposals, reviews)
        month = local.strftime("%Y-%m")
        # Without readable settings the next run, the private check and weekly ideas are unknown.
        known, upcoming = not rules.error, planned_at(local.date(), rules)
        if now >= upcoming or (batches and batches[0]["day"] >= local.date().isoformat()):
            upcoming = planned_at(local.date() + timedelta(days=1), rules)  # Each day runs once, even after an early first run.
        armed = known and rules.first and not batches  # The first run has no clock time to show.
        enabled = [m for m in MODELS if state.on(m)]
        blind = self._blind_days(ratings, reveals)
        recent = (local.date() - timedelta(days=scores.HOLD_DAYS)).isoformat()
        self.index = dict(
            at=utc_iso(now), state="Paused" if not state.on("all") else "Waiting for replies" if self.inflight else "Ready",
            revision=state.revision, shadow=rules.shadow if known else None, setup=rules.error,
            private_days=self.db.execute("SELECT count(DISTINCT b.day) FROM batches b JOIN jobs j ON j.batch=b.id "
                                         "WHERE b.shadow=1 AND j.status IN('valid','invalid')").fetchone()[0],
            private_goal=PRIVATE_DAYS, weekly=rules.weekly and not rules.shadow if known else None,
            next=utc_iso(upcoming) if known and not armed else None, month=month,
            waiting=WAITING[self.waiting[1]] if self.waiting else FIRST_RUN if armed else None,
            limit=str(rules.limit) if rules.limit else None, committed=str(self.committed(month)),
            models={m: self._account(rules, m, month, since) for m in MODELS},
            days=[dict(day=b["day"], frozen=b["sheet"] is not None, shadow=bool(b["shadow"]),
                       valid=counts.get(b["day"], {}).get("valid", 0), members=sum(counts.get(b["day"], {}).values()))
                  for b in batches],
            scores=scores.compare(self._rows(since), enabled, ratings, blind, {d for d in blind if d > recent}),
            ideas=scores.ideas(proposals, reviews), ideas_waiting=len({p["recipe"] for p in proposals} - set(reviews)),
            queue=queue, queue_left_out=left_out, idea_run=self._idea_run())
        atomic(self.home / "report" / "index.json", self.index)
