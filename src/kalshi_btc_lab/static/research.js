(() => {
  "use strict";
  const root = document.getElementById("research");
  if (!root) return;
  const frame = document.getElementById("research-body");
  const status = document.getElementById("research-status");
  // Two boxes, so a problem with one report never clears the other.
  const body = document.createElement("div"), failures = document.createElement("div");
  frame.replaceChildren(body, failures);
  const price = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
  const money = n => n == null ? "—" : price.format(Number(n));
  const when = iso => new Date(iso).toLocaleString();
  const reasons = obj => Object.entries(obj).map(([k, v]) => k + " (" + v + ")").join(" · ");
  function put(parent, tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    parent.append(el);
    return el;
  }
  function card(parent, heading) {
    const box = put(parent, "section", null, "card");
    put(box, "h3", heading);
    return box;
  }
  function metric(parent, title, value, note) {
    const box = put(parent, "div");
    put(box, "span", title);
    put(box, "strong", value);
    put(box, "small", note);
  }
  function budgets(parent, arms) {
    const panel = card(parent, "What changes with the budget?");
    put(panel, "p", "Each wallet starts separately with fixed limits. The table shows the last confirmed balances. Compare observation counts first. Missing outcomes are excluded and cash transfers never count as profit.");
    const wrap = put(panel, "div", null, "lab-table");
    wrap.tabIndex = 0;
    const table = put(wrap, "table");
    const head = put(put(table, "thead"), "tr");
    for (const label of ["Paper scenario", "Observed", "Net after fees", "Buys", "Fees", "Worst drop", "Flows", "Equity", "Slot cash", "Idle cash", "Cash skips"]) {
      put(head, "th", label).scope = "col";
    }
    const tb = put(table, "tbody");
    const names = {benchmark: "Fixed benchmark", stress: "Slow + half depth", deposit: "Jan 1 scenario", shortage: "Cash shortage"};
    for (const [name, a] of Object.entries(arms)) {
      const row = put(tb, "tr");
      put(row, "th", names[name] || money(name)).scope = "row";
      if (!a) {
        put(row, "td", "No confirmed results").colSpan = 10;
        continue;
      }
      for (const v of [a.observed, money(a.net), a.trades, money(a.fees), money(a.drawdown), money(a.flows), money(a.equity),
        money(a.available), money(a.idle), a.counts.state_cash || 0]) put(row, "td", v);
    }
    put(panel, "p", "Jan 1 models a possible $500 deposit on January 1, 2027 Pacific time only if the test spans that date. Added cash stays idle. The shortage test tries withdrawing $75 after four days and replacing it four days later.");
    for (const k of ["deposit", "shortage"]) {
      if (arms[k]?.actions.length) put(panel, "small", names[k] + " · " + arms[k].actions.join(", "));
    }
  }
  function evidence(parent, result) {
    if (!result.arms) return;
    const a = result.arms["100"], b = result.arms.benchmark;
    const panel = card(parent, "How did the $100 challenge compare?");
    const metrics = put(panel, "div", null, "lab-metrics");
    metric(metrics, "Challenger", money(a.net), a.trades + " buys · " + money(a.fees) + " in fees");
    metric(metrics, "Benchmark", money(b.net), b.trades + " buys · cash alone earned $0");
    metric(metrics, "Difference", money(result.delta), result.clean + " paired rounds");
    const stress = result.arms.stress;
    metric(metrics, "Stress test", money(stress?.net), "1.5 s orders · half depth · " + (stress?.observed ?? 0) + " / " + result.clean + " observed");
    if (stress?.observed !== result.clean) put(panel, "p", "Stress results are incomplete. This study cannot confirm an advantage.");
    put(panel, "p", "Worst drop " + money(a.drawdown) + " · longest run of losing rounds " + a.loss_streak +
      " · variation in daily differences " + money(result.day_sd) + " (sample standard deviation).");
    put(panel, "p", "The test needs " + (result.target / 96) + " full days, at least 90% coverage, 50 buys on each side and " + result.min_untied + " untied days per comparison. Only the final test checks for an advantage. Related days can make the evidence look stronger than it is.");
    if (result.vs_fixed) put(panel, "p", "Daily sign tests · benchmark p = " + result.vs_fixed.p.toPrecision(3) +
      " · cash p = " + result.vs_cash.p.toPrecision(3) + " · adjusted cutoff " + result.cutoff.toPrecision(3));
    put(panel, "p", "Difference by six-hour window (UTC) · " + Object.entries(result.regimes).map(([h, r]) =>
      h + ":00 " + money(r.delta) + " across " + r.n + " rounds").join(" · "));
    const detail = card(parent, "Could these orders have filled?");
    put(detail, "p", "The replay rechecks for 1.25 seconds and tries each order once after 0.25 seconds. Recorded depth can disappear. Queue position and real fills remain unknown.");
    put(detail, "p", (a.counts.orders || 0) + " orders · " + (a.counts.partial || 0) + " partial fills · " +
      (a.counts.cancelled || 0) + " with unfilled quantities · " + (a.counts.busy || 0) + " slot conflicts · " +
      (a.counts.changed || 0) + " changed checks.");
    put(detail, "p", "Cumulative purchase cost " + money(a.committed) + " · peak pending buy " + money(a.peak_reserved) +
      " · widest entry spread " + (a.max_spread == null ? "—" : (100 * a.max_spread).toFixed(2) + "¢") +
      " · least depth at the buy limit or better " + (a.min_depth ?? "—") + " contracts. Totals show settled rounds only.");
    budgets(parent, result.arms);
  }
  function render(data) {
    const out = document.createDocumentFragment(), r = data.research, q = data.quality;
    if (r && q) {
      if (data.computed_at) put(out, "p", "Figures as of " + when(data.computed_at) + " · reader checks through " + when(data.period) + ".");
      const f = r.forward_results, h = r.holdout_results;
      const first = card(out, f?.verdict || "No verdict yet");
      put(first, "p", "Last 24 hours in this study · " + r.day[1] + " usable of " + r.day[0] +
        " processed rounds. New-round net " + money(r.daily_net) + ". Missing results stay unknown.");
      const boxes = put(first, "div", null, "lab-metrics");
      metric(boxes, "Practice quality", q.clean + " / " + q.count, "Latest closed rounds · both readers");
      metric(boxes, "Study " + r.id, r.phase, r.target ? r.count + " / " + r.target + " processed" : "Updating");
      metric(boxes, "New evidence", f ? f.clean + " / " + f.rounds : "Pending", "Paired rounds after selection");
      metric(boxes, "In the queue", r.backlog, "Mature rounds ready for review");
      put(first, "p", r.plan ? "Next · keep the challenger fixed through the end of the trial. No automatic promotion." :
        "Next · screen the first 36 hours, freeze one portfolio and check it on 12 separate hours. No manual setup needed.");
      const study = card(out, "What is being tested?");
      put(study, "p", r.families + " distinct rule families · one to four slots · benchmark of seven contracts held until settlement with a $7 round limit.");
      if (r.plan) {
        put(study, "p", r.trials + " portfolios screened · " + r.rationale + ". Frozen " + when(r.frozen) + ". New rounds begin " + when(r.forward) + ".");
        const list = put(study, "ol");
        for (const [key, size] of r.plan.slots) put(list, "li", r.names[key] + " · " + size + " contracts");
        put(study, "p", r.plan.allocation + "% split equally · " + money(r.plan.cap) + " maximum per round.");
        for (const fold of r.folds) put(study, "p", "After " + fold.through + " training rounds · next window estimate " +
          money(fold.next?.net) + " from " + (fold.next_observed ?? "—") + " usable rounds. Screening only.");
        if (h) put(study, "p", "Historical check · " + h.clean + " / " + h.rounds + " observed · difference " + money(h.delta) + ". Separate from new evidence.");
      }
      if (f) evidence(out, f);
      const quality = card(out, "Which rounds were left out?");
      put(quality, "p", "Latest 24 hours · " + q.shared + " shared pauses of at least five seconds. " +
        q.delayed + " rounds had delayed samples. A delayed sample alone need not invalidate the round.");
      put(quality, "p", reasons(q.reasons) || "Both practice readers passed the initial screen.");
      put(quality, "p", "This study · " + r.usable + " usable of " + r.processed + ". " + r.late + " of " +
        r.diagnosed + " inspected shared pauses started with a late first frame. Reasons can overlap.");
      if (r.processed > r.usable) put(quality, "p", reasons(r.excluded));
      if (r.peak.samples) put(quality, "p", "Largest gaps on accepted books · start " + r.peak.opening.toFixed(2) +
        " s · end " + r.peak.closing.toFixed(2) + " s · fee age " + r.peak.max_fee_age + " s · collector delay " + r.peak.max_gate_ms + " ms.");
      if (r.completed.length) {
        const history = card(out, "Finished studies");
        for (const old of r.completed) {
          const detail = put(history, "details");
          detail.open = Boolean(body.querySelector("#study-" + old.id)?.open);
          detail.id = "study-" + old.id;
          put(detail, "summary", "#" + old.id + " · " + old.verdict + " · " + old.clean + " / " + old.rounds + " paired · difference " + money(old.delta));
          put(detail, "p", "Began " + when(old.start) + " · " + old.plan.slots.map(([key, size]) => key + " × " + size).join(" → ") +
            " · " + old.plan.allocation + "% assigned · " + money(old.plan.cap) + " round cap.");
          if (old.excluded) put(detail, "p", reasons(old.excluded));
          evidence(detail, old);
        }
      }
    }
    const health = card(out, "Research service");
    put(health, "p", "Local statistics · $0 in AI API charges · " + data.db_mb + " MB stored · " +
      data.peak_mb + " MB peak memory · " + data.cpu_s + " seconds of CPU since startup.");
    put(health, "small", "Practice only. No account connection or real orders. " + (r ? "Protocol " + r.version : ""));
    body.replaceChildren(out);
  }
  // --- Why each round failed ---
  const readers = {quiet: "Main reader", trials: "Trial reader"};
  const inputs = {calendar: "market calendar", quiet: "main reader’s records", trials: "trial reader’s records"};
  const clock = new Intl.DateTimeFormat("en-US", {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  const closing = new Intl.DateTimeFormat("en-US", {hour: "numeric", minute: "2-digit", timeZoneName: "short"});
  const span = r => clock.format(new Date(r.open)) + " to " + closing.format(new Date(r.close));
  // Cut, never round up. A pause of 4.999 must not look like the limit.
  const secs = n => (Math.floor(n * 100 + 1e-6) / 100).toFixed(2) + " s";
  function headline(r, limit) {
    if (!r.market) return "No single matching market is on record, so the readers could not be checked.";
    if (r.cause === "late_first_book") return "Late first book. The first saved update came " + secs(r.first_book) + " after the round opened.";
    if (r.cause === "other_pause") return "Usable prices paused for " + limit + " seconds or more. The first book was not late" +
      (r.first_book >= 0 ? ". It came " + secs(r.first_book) + " after the round opened." : ". It was saved before the round opened.");
    if (r.cause === "one_reader") return "Only one reader recorded a pause of " + limit + " seconds or more.";
    if (r.cause === "other_unmeasured") return "One reader recorded a pause of " + limit + " seconds or more. The other has no full measurement, so its pauses are unknown.";
    if (r.cause === "unknown") return "Both readers recorded a pause of " + limit + " seconds or more. The saved book cannot show yet whether the first update was late.";
    const codes = r.readers.flatMap(one => one.issues);
    if (codes.includes("missing")) return "A reader has no complete record for this round.";
    if (codes.includes("no_samples")) return "A reader recorded no usable prices for this round.";
    if (codes.includes("invalid_pause")) return "A recorded pause is not a valid measurement.";
    if (codes.includes("partial")) return "A reader covered only part of this round. Pauses outside that part are unknown.";
    return "Every measured pause was under " + limit + " seconds. Another check failed.";
  }
  function finding(r, limit) {
    const facts = [], has = code => r.issues.includes(code);
    if (has("missing")) facts.push("no complete record");
    if (has("no_samples")) facts.push("no usable prices");
    if (has("invalid_pause")) facts.push("pause not measured correctly");
    else if (r.pause != null && !has("missing") && !has("no_samples")) facts.push("longest pause " + secs(r.pause) + (has("pause") ? ", limit is under " + limit + " s" : ""));
    if (has("gap")) facts.push(r.gaps === 1 ? "1 break in the book" : (r.gaps ?? "Some") + " breaks in the book");
    if (has("partial")) facts.push("round only partly covered");
    return (readers[r.reader] || "Reader") + (r.issues.length ? " failed" : " passed") + (facts.length ? " · " + facts.join(" · ") : "");
  }
  function failureList(parent, rounds, limit) {
    const list = put(parent, "ol", null, "feed-rounds");
    for (const r of rounds) {
      const row = put(list, "li");
      put(put(row, "strong"), "time", span(r)).dateTime = r.open;
      put(row, "p", headline(r, limit));
      if (r.market) for (const one of r.readers) put(row, "small", finding(one, limit));
    }
  }
  let shown = "", latest = null, asked = 0, asking = false;
  function renderFailures(data) {
    const mark = JSON.stringify([data.state, data.stale && data.at, data.awaiting, data.missing, data.end, data.rounds]);
    if (mark === shown) return;
    const older = Boolean(failures.querySelector("details")?.open);
    const out = document.createDocumentFragment(), box = card(out, "Why did each round fail?");
    const missing = (data.missing || []).map(k => inputs[k]).filter(Boolean).join(", ");
    if (data.state !== "ready") {
      put(box, "p", (missing ? "Not available yet · " + missing + "." : "The round summary is not available right now.") + " Retrying automatically.");
    } else {
      if (data.stale) put(box, "p", "This check is out of date. It was made " + when(data.at) + ". Retrying automatically.");
      put(box, "p", data.failed + " of " + data.count + " closed rounds failed · " + when(data.start) + " to " + when(data.end) + " · newest first.");
      if (data.awaiting) put(box, "p", "The round that just closed will appear here once both readers finish recording it.");
      put(box, "p", "A clean round needs one matching market. Both readers must also have usable prices, no breaks in the book, full coverage and every pause under " +
        data.limit + " seconds. This is only the first screen. The final replay can still leave a round out.");
      if (data.failed) failureList(box, data.rounds.slice(0, 12), data.limit);
      else put(box, "p", "Every round passed this screen.");
      if (data.rounds.length > 12) {
        const rest = put(box, "details");
        rest.open = older;
        put(rest, "summary", "Show " + (data.rounds.length - 12) + " older failed rounds");
        failureList(rest, data.rounds.slice(12), data.limit);
      }
    }
    failures.replaceChildren(out);
    shown = mark;
  }
  async function refreshFailures() {
    if (asking || document.hidden || location.hash !== "#research" || frame.hidden) return;
    // Wall time, because some browsers stop the page timer while the device sleeps.
    const since = Date.now() - asked;
    // A tab can come back hours later. Mark the old list before asking for a new one.
    if (latest?.state === "ready" && latest.age * 1000 + since > 180000) renderFailures({...latest, stale: true});
    if (since >= 0 && since < (latest?.awaiting ? 25000 : 55000)) return;
    asking = true;
    try {
      const reply = await fetch("/api/practice/research/rounds", {cache: "no-store", signal: AbortSignal.timeout(10000)});
      if (!reply.ok) throw new Error();
      const data = await reply.json();
      renderFailures(data);
      latest = data;
      asked = Date.now();
    } catch {
      // Say so instead of leaving an old list that looks current.
      latest = null;
      asked = 0;
      renderFailures({state: "unavailable"});
    } finally { asking = false; }
  }
  // The analyst view hides this panel. Catch up when the owner comes back to the briefing.
  document.getElementById("research-views")?.addEventListener("click", () => setTimeout(refreshFailures));

  let busy = false, briefed = 0;
  async function refresh() {
    refreshFailures();
    if (busy || document.hidden || location.hash !== "#research") return;
    if (briefed && Date.now() - briefed > 100000) status.textContent = "Checking for an update. The figures below may be old.";
    busy = true;
    try {
      const reply = await fetch("/api/practice/research", {cache: "no-store", signal: AbortSignal.timeout(10000)});
      if (!reply.ok) throw new Error();
      const data = await reply.json(), age = Date.now() - Date.parse(data.at);
      status.textContent = (age >= -10000 && age < 100000 ? data.state : "Stale report") + " · service update " + when(data.at);
      render(data);
      briefed = Date.now();
    } catch {
      status.textContent = "Research unavailable. Retrying automatically.";
      body.replaceChildren();
    } finally { busy = false; }
  }
  addEventListener("hashchange", refresh);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 30000);
  refresh();
})();
