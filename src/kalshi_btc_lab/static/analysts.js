/* Owner-only analyst view and Settings. All text enters the page through textContent. */
(() => {
  "use strict";
  const panel = document.getElementById("analysts");
  const views = document.getElementById("research-views");
  const controls = document.getElementById("analysts-controls");
  const settings = document.getElementById("settings-analysts");
  if (!panel || !views || !controls || !settings) return;
  const home = controls.parentElement;
  const route = "/api/practice/analysts";
  const el = id => document.getElementById("analysts-" + id);
  // Everything the owner has picked but not saved lives here, so a redraw can never change it.
  const chosen = {day: "", show: "all", left: "", right: "", decisions: {}};
  let data = null, report = null, missing = "", view = "briefing", running = null, again = false, saving = false;
  let failure = "";  // Why the last read failed.
  const inSettings = () => location.hash === "#settings";
  const reading = () => location.hash === "#research" && view === "analysts";

  const usd = (n, digits = 2) => new Intl.NumberFormat("en-US",
    {style: "currency", currency: "USD", minimumFractionDigits: digits, maximumFractionDigits: digits}).format(Number(n));
  // The schedule is set in Pacific time. Show every time in that zone and name it, wherever the browser is.
  const when = iso => new Date(iso).toLocaleString("en-US", {month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
    timeZone: "America/Los_Angeles", timeZoneName: "short"});
  const dayName = day => new Date(day + "T12:00:00Z").toLocaleDateString("en-US",
    {month: "short", day: "numeric", year: "numeric", timeZone: "UTC"});
  const ratio = (a, b) => b ? a + " of " + b : "—";
  const plural = (n, one, many) => n + " " + (n === 1 ? one : many);

  function put(parent, tag, text, options = {}) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    const {cls, label, ...attributes} = options;
    if (cls) node.className = cls;
    if (label) node.dataset.label = label;
    for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, v);
    parent.append(node);
    return node;
  }
  function button(parent, text, id, action, options = {}) {
    const node = put(parent, "button", text, {type: "button", id: "analysts-" + id, ...options});
    node.disabled = saving;
    node.addEventListener("click", action);
    return node;
  }
  function select(parent, title, id, choices, value, change) {
    const label = put(parent, "label", title);
    const node = put(label, "select", null, {id: "analysts-" + id});
    for (const [key, name] of choices) node.append(new Option(name, key));
    if (choices.some(([key]) => key === value)) node.value = value;
    if (change) node.addEventListener("change", () => change(node.value));
    return node;
  }
  function table(parent, title, heads, rows) {
    const wrap = put(parent, "div", null, {cls: "lab-table", tabindex: "0", role: "region", "aria-label": title});
    const grid = put(wrap, "table");
    const head = put(put(grid, "thead"), "tr");
    for (const text of heads) put(head, "th", text, {scope: "col"});
    const body = put(grid, "tbody");
    for (const [name, ...cells] of rows) {
      const row = put(body, "tr");
      put(row, "th", name, {scope: "row"});
      cells.forEach((cell, i) => {
        const box = put(row, "td", typeof cell === "function" ? null : cell ?? "—", {label: heads[i + 1]});
        if (typeof cell === "function") cell(box);
      });
    }
  }
  // Redraw a section only when its data changes, so typing, focus and scrolling survive a refresh.
  const drawn = new Map();
  function draw(id, value, build) {
    const node = el(id), mark = JSON.stringify([value, saving]);
    if (drawn.get(id) === mark) return;
    const focus = node.contains(document.activeElement) ? document.activeElement.id : "";
    const open = [...node.querySelectorAll("details[open]")].map(d => d.id);
    let out = document.createDocumentFragment();
    try {
      build(out);
    } catch {
      // A damaged report may spoil its own section but never the switches or the other sections.
      out = document.createDocumentFragment();
      put(out, "p", "This section could not be shown. Retrying with the next report.");
    }
    node.replaceChildren(out);
    for (const key of open) { const d = document.getElementById(key); if (d) d.open = true; }
    if (focus) document.getElementById(focus)?.focus({preventScroll: true});
    drawn.set(id, mark);
  }

  async function call(path, init = {}) {
    const reply = await fetch(route + path, {credentials: "same-origin", cache: "no-store",
      signal: AbortSignal.timeout?.(10000), ...init});
    if (reply.status === 401) location.assign("/login");
    const body = await reply.json();
    if (!reply.ok) throw Object.assign(new Error(body.error || "The analysts are unavailable."), {status: reply.status});
    return body;
  }
  async function save(path, body, saved) {
    if (saving) return;
    const focus = document.activeElement?.id;
    // A refused switch travels with the controls. A refused score or review stays in Research, even if it arrives late.
    const problem = el(path === "/switch" ? "error" : "research-error");
    saving = true;
    problem.textContent = "";
    render();
    try {
      await call(path, {method: "POST", body: JSON.stringify(body),
        headers: {"Content-Type": "application/json", "X-Practice-CSRF": controls.dataset.token}});
      saved?.();
    } catch (err) {
      problem.textContent = err.status ? err.message : path === "/switch" ?
        "The change could not be confirmed. Check the setting shown here before trying again." :
        "The request could not be confirmed. Check the result below before trying again.";
    } finally {
      saving = false;
      // Read the result back even if the owner has moved to another page.
      await update();
      render();
      // Disabled buttons drop keyboard focus while saving. Put it back unless the owner has moved on.
      if (focus && document.activeElement === document.body) document.getElementById(focus)?.focus({preventScroll: true});
    }
  }

  // --- Switches and cost ---
  function sum(models, key) {
    const known = models.filter(m => m[key] != null);
    const total = usd(known.reduce((n, m) => n + Number(m[key]), 0));
    if (!models.length) return usd(0);
    if (!known.length) return "Unknown";
    return known.length === models.length ? total : "At least " + total + " · " + (models.length - known.length) + " unknown";
  }
  // A call without a confirmed charge makes every total a lower bound.
  function spent(models) {
    const total = sum(models, "spent"), open = models.reduce((n, m) => n + (m.unpriced || 0), 0);
    if (!open || total === "Unknown") return {value: total, note: ""};
    return {value: total.startsWith("At least") ? total : "At least " + total,
      note: plural(open, "call", "calls") + " unconfirmed · up to " + usd(models.reduce((n, m) => n + Number(m.reserved || 0), 0)) + " more"};
  }
  function switches(out) {
    const {models, running} = data;
    button(out, running ? "Pause all calls" : "Resume calls", "pause",
      () => save("/switch", {target: "all", on: !running, revision: data.revision}));
    if (!running) put(out, "p", "Calls are paused. Your choices below are kept. After you resume, calls start with the next planned run.");
    table(out, "Analyst switches", ["Analyst", "Switch", "Provider setup", "Last result", "Next run", "This month", "30-day estimate"],
      models.map(m => [m.name,
        box => button(box, m.on ? "On" : "Off", "switch-" + m.id,
          () => save("/switch", {target: m.id, on: !m.on, revision: data.revision}),
          {role: "switch", "aria-checked": String(m.on), "aria-label": m.name, cls: "analysts-switch"}),
        box => {
          put(box, "span", m.status);
          if (m.note) put(box, "small", m.note);
          if (m.verified_on) put(box, "small", "Rates verified " + dayName(m.verified_on));
        },
        box => {
          put(box, "span", m.last ? m.last.state + " · " + dayName(m.last.day) : "None yet");
          if (m.last?.reason) put(box, "small", m.last.reason);
        },
        !m.on ? "Off" : m.next ? when(m.next) : !running ? "Paused" : m.status === "Setup needed" ? "Needs setup" : "Unknown until the worker reports",
        box => {
          put(box, "span", m.spent == null ? "Unknown" : (m.unpriced ? "At least " : "") + usd(m.spent, 4));
          if (m.unpriced) put(box, "small", plural(m.unpriced, "call", "calls") + " unconfirmed · up to " + usd(m.reserved, 4) + " more");
          if (m.earlier?.length) put(box, "small", "Includes earlier calls by " + m.earlier.join(" and "));
          if (m.limit) put(box, "small", "Limit " + usd(m.limit));
        },
        box => { put(box, "span", m.estimate == null ? "Unknown" : usd(m.estimate)); if (m.estimate != null) put(box, "small", "From " + m.basis); }]));
    put(out, "p", "Provider setup does not show your credit balance. Paid requests need credits in your own account with each provider you turn on. Your choices stay saved if credits run out or a spending limit is reached.");
    const on = models.filter(m => m.on), month = spent(models);
    const totals = put(out, "div", null, {cls: "lab-metrics"});
    for (const [title, value, note] of [
      ["Enabled estimate", sum(on, "estimate"), on.length + (on.length === 1 ? " analyst" : " analysts") + " for 30 days"],
      ["All six estimate", sum(models, "estimate"), "If every switch stayed on"],
      ["Spent this month", month.value, [month.note, data.limit ? "Combined limit " + usd(data.limit) : "No limit reported",
        data.online ? "" : "As last reported"].filter(Boolean).join(" · ")]]) {
      const box = put(totals, "div");
      put(box, "span", title);
      put(box, "strong", value);
      put(box, "small", note);
    }
    put(out, "p", "An analyst you turn on joins the next planned run. Turning it off cancels waiting work. A request already sent can still cost money, and its answer will not be used. Charges are worked out from your saved rates. Estimates exclude taxes and unconfirmed calls and can miss extra reasoning charges.");
  }

  // --- Briefing ---
  function brief(parent, b) {
    if (b.abstain) return void put(parent, "p", "Nothing useful to add today.");
    put(parent, "p", "Look here first", {cls: "analysts-label"});
    put(parent, "p", b.focus, {cls: "analysts-focus"});
    const group = (title, items, build) => {
      if (!items.length) return;
      put(parent, "p", title, {cls: "analysts-label"});
      const list = put(parent, "ul");
      for (const item of items) build(put(list, "li"), item);
    };
    group("What changed", b.changes, (li, c) => { put(li, "span", c.text); put(li, "small", c.note); });
    group("Possible causes", b.causes, (li, c) => {
      put(li, "strong", c.title);
      put(li, "small", c.confidence);
      put(li, "p", c.text);
      for (const fact of c.evidence) put(li, "small", fact);
      put(li, "p", "Check · " + c.check);
    });
    group("Why the evidence is limited", b.limits, (li, c) => {
      put(li, "strong", c.title);
      put(li, "p", c.text);
      put(li, "small", c.evidence);
    });
    put(parent, "p", "Suggested next step", {cls: "analysts-label"});
    put(parent, "p", b.next);
  }
  function briefing(out) {
    if (!data.days?.length) {
      put(out, "p", "No morning fact sheet has been saved yet. The daily briefing keeps working without any analysts.");
      return;
    }
    select(out, "Morning", "day", data.days.map(d => [d.day, dayName(d.day) + (!d.frozen ? " · skipped" : d.shadow ? " · private check" :
      d.members ? " · " + d.valid + " of " + d.members + " answered" : " · statistics only")]), chosen.day,
      value => { chosen.day = value; report = null; missing = ""; render(); refresh(); });
    if (!report) return void put(out, "p", missing || "Loading this morning’s sheet…");
    if (!report.facts) return void put(out, "p", "Skipped. " + report.reason + ". No request was sent.");
    const lead = put(out, "div", null, {cls: "lab-callout"});
    put(lead, "strong", report.conclusion[0]);
    for (const line of report.conclusion.slice(1)) put(lead, "p", line);
    put(lead, "small", "Written by the statistics engine · figures as of " + when(report.cutoff));
    const details = put(out, "details", null, {id: "analysts-facts"});
    put(details, "summary", "See every figure the analysts received");
    table(details, "Fact sheet", ["Figure", "Value", "Since the last sheet", "Window", "Measured for", "Compared with"],
      report.facts.map(f => [f.label, f.value, f.change, f.window, f.arm, f.comparator]));

    const answers = report.entries.filter(e => e.brief);
    const cards = [...answers.map(e => ({key: e.label, title: e.name, note: e.version ? "Reported model " + e.version : "Name hidden for scoring", ...e})),
      {key: "template", title: "Statistics template", note: "Written by fixed rules without a model", brief: report.template}];
    if (report.pending) put(out, "p", "Waiting for " + plural(report.pending, "analyst", "analysts") +
      ". Answers appear together after the last one finishes, so an early reply cannot give away its author.");
    else if (!answers.length) put(out, "p", report.shadow && report.entries.length ?
      "Answers from this private check stay hidden. The template below uses fixed rules." :
      "No analyst answer is available for this morning. The template below uses fixed rules.");
    const show = cards.some(c => c.key === chosen.show) ? chosen.show : "all";
    if (answers.length) select(out, "Show", "show", [["all", "Side by side"], ...cards.map(c => [c.key, c.title])], show,
      value => { chosen.show = value; render(); });
    if (!report.named && !report.pending) {
      const blind = put(out, "div", null, {cls: "analysts-blind"});
      put(blind, "p", "Score each answer before seeing who wrote it. Names appear after the last score. Showing them early ends scoring for this morning.");
      button(blind, "Show names without scoring", "reveal", () => save("/reveal", {day: report.day}));
    }
    const grid = put(out, "div", null, {cls: "analysts-grid"});
    for (const card of cards.filter(c => show === "all" || c.key === show)) {
      const box = put(grid, "article", null, {cls: "analysts-answer"});
      put(box, "h4", card.title);
      put(box, "small", card.note);
      brief(box, card.brief);
      if (card.key === "template") continue;
      if (card.score) put(box, "p", "Your score · " + card.score + " of 5");
      else if (!report.named) {
        const scale = put(box, "div", null, {cls: "analysts-score", role: "group", "aria-label": "How useful was " + card.title + ", from 1 to 5"});
        put(scale, "span", "How useful was this?");
        for (let n = 1; n <= 5; n++) button(scale, String(n), "score-" + card.key + "-" + n,
          () => save("/rate", {day: report.day, label: card.key, score: n}), {"aria-label": n + " of 5"});
      }
    }
    const absent = report.entries.filter(e => !e.brief);
    if (absent.length) {
      put(out, "p", "Without a published answer", {cls: "analysts-label"});
      const list = put(out, "ul");
      for (const e of absent) put(list, "li", e.name + " · " + e.state + (e.reason ? " · " + e.reason : ""));
    }
  }

  // --- Comparison ---
  function comparison(out) {
    const s = data.scores;
    if (!s) return void put(out, "p", "Comparisons appear after the analyst worker reports.");
    const rows = build => data.models.filter(m => s.models[m.id]).map(m => [m.name, ...build(s.models[m.id], m)]);
    put(out, "p", "Last " + s.days + " days. The first review is a checkpoint. There is no blended score and no overall winner. A new model version or setting starts a new history.");
    if (s.held) put(out, "p", "Accuracy leaves out " + plural(s.held, "recent morning", "recent mornings") +
      " until you score every answer, show the names or a week passes. Otherwise these totals could give away an author.");
    put(out, "h4", "Briefing accuracy");
    table(out, "Briefing accuracy", ["Analyst", "Correct references", "Verdict matched", "Unsupported claims", "Blind usefulness", "History since"],
      rows(({quality: q, since, histories}) => [ratio(q.correct, q.references), ratio(q.verdicts, q.answered), q.answered ? q.unsupported : "—",
        q.ratings ? q.usefulness + " of 5 · " + q.ratings + " scored" : "Not scored",
        since ? dayName(since) + (histories > 1 ? " · " + (histories - 1) + " earlier" : "") : "—"]));
    put(out, "h4", "Reliability");
    table(out, "Reliability", ["Analyst", "Scheduled", "Valid", "Rejected", "Failed", "Late", "Skipped", "Template used instead", "Typical reply"],
      rows(({reliability: r}) => [r.scheduled, r.valid, r.rejected, r.failed, r.late, r.skipped, ratio(r.template_days, r.scheduled),
        r.median_seconds == null ? "—" : r.median_seconds + " s"]));
    put(out, "small", "Days when an analyst was off, paused or not set up are left out. Private checks count here.");
    put(out, "h4", "Head to head");
    const names = data.models.map(m => [m.id, m.name]);
    // A page left open across an upgrade may still hold an analyst that is no longer listed.
    const listed = id => names.some(([key]) => key === id);
    if (!listed(chosen.left)) chosen.left = names[0][0];
    if (!listed(chosen.right)) chosen.right = names[1][0];
    const picks = put(out, "div", null, {cls: "lab-fields"});
    select(picks, "First analyst", "left", names, chosen.left, value => { chosen.left = value; render(); });
    select(picks, "Second analyst", "right", names, chosen.right, value => { chosen.right = value; render(); });
    const pair = s.pairs.find(p => p.models[chosen.left] && p.models[chosen.right]);
    if (chosen.left === chosen.right) put(out, "p", "Choose two different analysts.");
    else if (!pair) put(out, "p", "This comparison appears after the analyst worker reports.");
    else overlap(out, pair, [chosen.left, chosen.right], "Head to head", s.minimum);
    if (s.everyone || !data.scores_current) {
      put(out, "h4", "All enabled analysts");
      if (s.everyone) overlap(out, s.everyone, Object.keys(s.everyone.models), "All enabled analysts", s.minimum);
      else put(out, "p", "Updating after a switch or model change.");
    }
    put(out, "h4", "Research ideas");
    put(out, "p", (data.ideas_waiting ? plural(data.ideas_waiting, "recipe waits", "recipes wait") + " for your review. " : "") +
      "A draft counts for its analyst after your first decision, because an earlier count would give away the author.");
    table(out, "Research ideas", ["Analyst", "Reviewed drafts", "Distinct", "Only from this analyst", "Approved", "Rejected", "Set aside", "Selected", "Tested"],
      data.models.filter(m => data.ideas?.[m.id]).map(m => {
        const i = data.ideas[m.id];
        return [m.name, i.submitted, i.distinct, i.only_here, i.approved, box => {
          put(box, "span", i.rejected);
          for (const [reason, n] of Object.entries(i.reasons)) put(box, "small", data.reasons.reject[reason] + " · " + n);
        }, i.parked, "Needs a protocol", "Needs a protocol"];
      }));
    put(out, "h4", "Cost");
    table(out, "Cost", ["Analyst", "Daily briefing spend", "Cost per valid briefing", "Cost per tested idea"],
      rows(({cost: c}) => [(c.unpriced ? "At least " : "") + usd(c.known, 4) + (c.unpriced ? " · " + plural(c.unpriced, "call", "calls") + " unconfirmed" : ""),
        c.per_valid == null ? (c.unpriced ? "Unknown" : "—") : usd(c.per_valid, 4), "No idea tested yet"]));
  }
  function overlap(out, group, ids, title, minimum) {
    const days = group.paired === 1 ? " shared day" : " shared days";
    put(out, "p", group.paired + days + " with a completed answer to the same sheet." +
      (group.enough ? "" : " That is too little overlap. At least " + minimum + " are needed before comparing."));
    if (!group.enough) return;
    table(out, title, ["Analyst", "Valid", "Correct references", "Verdict matched", "Unsupported claims", "Blind usefulness"], ids.map(id => {
      const q = group.models[id];
      return [data.models.find(m => m.id === id)?.name || id, ratio(q.valid, q.answered), ratio(q.correct, q.references), ratio(q.verdicts, q.answered),
        q.unsupported, q.ratings ? q.usefulness + " of 5 · " + q.ratings + " scored together" : "Not scored together"];
    }));
  }

  // --- Ideas ---
  function queue(out) {
    put(out, "p", "Drafts are frozen when they arrive. Approval only recommends a recipe for a reviewed catalogue release. It does not enter discovery, start a test or change the current study.");
    if (data.idea_run) put(out, "p", "Last weekly run · " + dayName(data.idea_run.day) + " · " +
      (Object.entries(data.idea_run.outcomes).map(([k, n]) => k + " " + n).join(" · ") || "no analysts enabled"));
    if (!data.queue.length) return void put(out, "p", data.weekly == null ? "No drafts yet. The weekly ideas setting is unknown until the worker can read it." :
      data.weekly ? "No drafts yet. Enabled analysts may suggest up to three ideas each Monday." :
      "Weekly ideas are off. The operator can turn them on after the private check.");
    for (const item of data.queue) {
      const box = put(out, "article", null, {cls: "analysts-draft"});
      put(box, "h4", item.text);
      put(box, "span", item.decision ? data.decisions[item.decision] : "Waiting for your review", {cls: "analysts-pill"});
      if (item.known) put(box, "p", item.known + " already uses this recipe.");
      if (item.extra) put(box, "p", item.extra + " Review it as a note only.");
      if (item.proposers.length > 1) put(box, "p", item.proposers.length + " proposals for the same recipe. Each one keeps its credit.");
      for (const p of item.proposers) {
        put(box, "p", p.name + " · idea " + p.rank + " · " + dayName(p.day) + (p.version ? " · " + p.version : ""), {cls: "analysts-label"});
        const list = put(box, "ul");
        put(list, "li", p.mechanism);
        put(list, "li", "Expected · " + p.expectation);
        put(list, "li", "Proved wrong if · " + p.falsifier);
        put(list, "li", "Fact sheet " + p.digest.slice(0, 12) + (p.created ? " · frozen " + when(p.created) : ""));
      }
      const row = put(box, "div", null, {cls: "lab-fields"});
      const choices = Object.entries(data.reasons).filter(([decision]) => decision !== "approve" || !item.extra)
        .flatMap(([decision, reasons]) => Object.entries(reasons).map(([reason, text]) =>
          [decision + "|" + reason, {approve: "Approve", park: "Set aside", reject: "Reject"}[decision] + " · " + text]));
      // Nothing is preselected. The pick survives redraws and failed saves until it is saved.
      const pick = select(row, item.decision ? "Change the decision" : "Decision", "decision-" + item.recipe,
        [["", "Choose a decision"], ...choices], chosen.decisions[item.recipe] || "", value => {
          chosen.decisions[item.recipe] = value;
          commit.disabled = saving || !value;
        });
      const commit = button(row, "Save decision", "save-" + item.recipe, () => {
        const [decision, reason] = pick.value.split("|");
        if (reason) save("/review", {recipe: item.recipe, decision, reason, seen: item.seen},
          () => { delete chosen.decisions[item.recipe]; });
      });
      commit.disabled = saving || !pick.value;
      if (item.history.length) {
        const past = put(box, "details", null, {id: "analysts-history-" + item.recipe});
        put(past, "summary", "Review history");
        const list = put(past, "ul");
        for (const h of item.history) put(list, "li", when(h.at) + " · " + data.decisions[h.decision] + " · " + data.reasons[h.decision][h.reason]);
      }
    }
    if (data.queue_left_out) put(out, "p", plural(data.queue_left_out, "older recipe is", "older recipes are") + " kept in the worker’s records but not listed here.");
  }

  function statusLine() {
    // A missing or old report proves nothing about the worker. It may still be sending.
    if (!data.online) return "Worker status unknown" + (data.at ? " since " + when(data.at) : ". It has not reported yet") +
      ". It may still be running. The switches and Pause all calls keep working, and the worker checks them before every request.";
    const parts = [data.setup || data.state];
    if (data.waiting) parts.push(data.waiting);
    if (data.next && data.running) parts.push("next planned run " + when(data.next));
    if (data.shadow) parts.push("private check " + data.private_days + " of " + data.private_goal + " days, answers stay hidden");
    return parts.join(" · ");
  }
  function render() {
    // A failed read stays on screen until one succeeds, so old settings never look current.
    if (failure || data) el("status").textContent = failure || statusLine();
    if (!data) return;
    draw("switches", [data.models, data.running, data.revision, data.limit, data.online], switches);
    if (!reading()) return;
    draw("brief", [data.days, report, missing, chosen.day, chosen.show], briefing);
    draw("scores", [data.scores, data.scores_current, data.ideas, data.ideas_waiting, chosen.left, chosen.right], comparison);
    draw("queue", [data.queue, data.queue_left_out, data.weekly, data.idea_run], queue);
  }
  // The controls load first and on their own. A missing or damaged morning can only affect its own section.
  async function load() {
    try {
      data = await call("");
      failure = "";
    } catch (err) {
      failure = (err.status === 403 || err.status === 503 ? err.message : "The analysts could not be loaded.") +
        (data ? " Settings shown here may be out of date." : "") + " Retrying automatically.";
      render();
      return;
    }
    const days = data.days || [];
    if (!days.some(d => d.day === chosen.day)) chosen.day = days[0]?.day || "";
    const day = chosen.day;
    if (report?.day !== day) report = null;
    render();
    // Only the Research view needs a morning. Settings never asks for one.
    if (!day || !reading()) return;
    let detail = null, problem = "";
    try {
      detail = await call("/day/" + day);
    } catch (err) {
      problem = (err.status === 404 ? err.message : "This morning could not be loaded.") + " The switches still work. Retrying automatically.";
    }
    if (day !== chosen.day) return;
    // Keep an already loaded sheet through a brief interruption.
    if (detail || !report) { report = detail; missing = problem; }
    render();
  }
  function refresh() {
    if (!document.hidden && (reading() || inSettings())) update();
  }
  function update() {
    if (running) { again = true; return running; }
    running = (async () => {
      try {
        do { again = false; await load(); } while (again);
      } finally { running = null; }
    })();
    return running;
  }
  function show(next) {
    view = next;
    for (const node of views.children) node.setAttribute("aria-pressed", String(node.dataset.view === view));
    const analysts = view === "analysts";
    panel.hidden = !analysts;
    document.getElementById("research-body").hidden = document.getElementById("research-status").hidden = analysts;
    document.getElementById("research-title").textContent = analysts ? "Research analysts" : "Daily briefing";
  }
  // Settings and Research share one set of controls. Moving it keeps its handlers, state and any save in progress.
  function arrive() {
    const place = inSettings() ? settings : home;
    if (controls.parentElement !== place) {
      const focused = controls.contains(document.activeElement) ? document.activeElement : null;
      place.append(controls);
      focused?.focus({preventScroll: true});
    }
    render();
    refresh();
  }
  views.addEventListener("click", event => {
    const next = event.target.closest("button")?.dataset.view;
    if (!next) return;
    show(next);
    render();
    refresh();
  });
  // The link itself changes the page. This picks the view that opens there.
  document.getElementById("settings-read").addEventListener("click", () => show("analysts"));
  addEventListener("hashchange", arrive);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 15000);
  arrive();
})();
