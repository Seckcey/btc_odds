/* Five-Minute Favorites. Read-only paper results. All text enters the page through textContent. */
(() => {
  "use strict";
  const root = document.getElementById("favorites");
  if (!root) return;
  const el = name => document.getElementById("favorites-" + name);
  const route = "/api/practice/favorites";
  const NAMES = {forward: "Forward test", history: "History replay"};
  const STATUS = {active: "Active", budget_too_small: "Budget too small", bankrupt: "Bankrupt"};
  const RANK = Object.keys(STATUS);
  const STATES = {settled: "Settled", open: "Waiting for the result", missed: "Missed"};

  // Everything the reader picked lives here, so a refresh never changes the view.
  const chosen = {mode: "", sort: "net", down: true, key: ""};
  let data = null, detail = null, wanted = "", failure = "", busy = false;

  const known = v => v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));
  const dollars = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"});
  const money = v => known(v) ? dollars.format(Number(Number(v).toFixed(2)) || 0) : "—";
  const gain = v => (known(v) && Number(Number(v).toFixed(2)) > 0 ? "+" : "") + money(v);
  const percent = v => known(v) ? Number(v).toFixed(2) + "%" : "—";
  const cents = v => known(v) ? Number((Number(v) * 100).toFixed(2)) + "¢" : "—";
  const count = v => known(v) ? Number(v).toLocaleString("en-US") : "—";
  const games = n => count(n) + (Number(n) === 1 ? " game" : " games");
  const when = iso => iso && !Number.isNaN(Date.parse(iso)) ? new Date(iso).toLocaleString("en-US",
    {month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short"}) : "unknown";
  const rows = mode => data?.[mode]?.recipes || [];
  const enough = r => r.settled >= data.minimum;
  const reason = code => data.reasons[code] || "Another reason";
  const tone = v => !known(v) || !Number(v) ? "" : Number(v) > 0 ? "favorites-up" : "favorites-down";

  function put(parent, tag, text, attributes = {}) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    for (const [k, v] of Object.entries(attributes)) if (v != null && v !== "") node.setAttribute(k, v);
    parent.append(node);
    return node;
  }
  function card(parent, title) {
    const box = put(parent, "section", null, {class: "card"});
    put(box, "h3", title);
    return box;
  }
  function table(parent, title) {
    const wrap = put(parent, "div", null, {class: "lab-table", tabindex: "0", role: "region", "aria-label": title});
    const grid = put(wrap, "table");
    return {head: put(put(grid, "thead"), "tr"), body: put(grid, "tbody")};
  }

  // Redraw a section only when its data changes, so focus, scrolling and open details survive a refresh.
  const drawn = new Map();
  function draw(name, value, build) {
    const node = el(name), mark = JSON.stringify(value);
    if (drawn.get(name) === mark) return;
    const focus = node.contains(document.activeElement) ? document.activeElement.id : "";
    const places = [...node.querySelectorAll(".lab-table")].map(t => [t.scrollLeft, t.scrollTop]);
    let out = document.createDocumentFragment();
    try {
      build(out);
    } catch {
      // A damaged report may spoil its own section but never the others.
      out = document.createDocumentFragment();
      put(out, "p", "This section could not be shown. Retrying with the next report.");
    }
    node.replaceChildren(out);
    [...node.querySelectorAll(".lab-table")].forEach((t, i) => {
      if (places[i]) [t.scrollLeft, t.scrollTop] = places[i];
    });
    if (focus) document.getElementById(focus)?.focus({preventScroll: true});
    drawn.set(name, mark);
  }

  // --- Both experiments at a glance. Their figures are never added together. ---
  function leader(mode) {
    const ranked = rows(mode).filter(r => r.settled > 0)
      .sort((a, b) => b.net - a.net || a.max_drawdown - b.max_drawdown || a.gap - b.gap || a.percent - b.percent);
    const ready = ranked.filter(enough);
    return {best: ready[0] || ranked[0], early: !ready.length};
  }
  function glance(out) {
    for (const mode of ["forward", "history"]) {
      const box = put(out, "article", null, {class: "card", "data-experiment": mode}), report = data[mode];
      put(box, "h3", NAMES[mode]);
      if (!report) {
        put(box, "p", "No report yet. This experiment starts by itself with its paper service.");
        continue;
      }
      put(box, "p", mode === "forward" ? "New games only, judged live since " + when(report.boundary) + "." :
        "Recorded games that opened before " + when(report.boundary) + ", replayed in order.");
      const {best, early} = leader(mode);
      let line = "No qualifying game has settled yet.";
      if (best && early) line = "Early leader · " + best.name + " · " + gain(best.net) + " after " + games(best.settled) + ". At least " +
        data.minimum + " settled games are needed before ranking.";
      else if (best) line = (best.net > 0 ? "Ahead so far · " : "Nothing is ahead. Closest · ") + best.name + " · " +
        gain(best.net) + " (" + percent(best.roi_percent) + ") after " + games(best.settled) + " · worst drop " + percent(best.max_drawdown_percent) + ".";
      put(box, "p", line, {class: "favorites-lead"});
      const c = report.coverage || {};
      put(box, "p", games(c.evaluated) + " judged of " + count(c.expected) + " quarter hours.");
      put(box, "small", (report.online ? report.state : "Out of date. The paper service has stopped reporting") +
        " · last checked " + when(report.at) + " · figures from " + when(report.computed_at));
      if (mode === "forward" && report.online && report.next_cutoff) put(box, "small", "Next decision " + when(report.next_cutoff));
    }
  }
  function both(out) {
    const box = card(out, "Which combinations hold up?");
    const past = new Map(rows("history").filter(r => enough(r) && r.net > 0).map(r => [r.key, r]));
    const kept = rows("forward").filter(r => enough(r) && r.net > 0 && past.has(r.key)).sort((a, b) => b.net - a.net);
    if (!kept.length) put(box, "p", "None yet. A combination appears here once it is ahead in both experiments, with at least " + data.minimum + " settled games in each.");
    else {
      const list = put(box, "ul");
      for (const r of kept) put(list, "li", r.name + " · forward " + gain(r.net) + " over " + games(r.settled) +
        " · history " + gain(past.get(r.key).net) + " over " + games(past.get(r.key).settled));
    }
    put(box, "small", "All 20 wallets bet on the same games, so a run of good combinations is one piece of evidence, not many.");
  }

  // --- The sortable comparison ---
  const plain = key => r => r[key];
  const COLUMNS = [
    ["gap", "Gap needed", r => "$" + r.gap], ["percent", "Cash per game", r => r.percent + "%"],
    ["net", "Net profit", r => gain(r.net), plain("net")], ["roi_percent", "Return", r => percent(r.roi_percent), plain("roi_percent")],
    ["balance", "Balance", r => money(r.balance)], ["settled", "Settled", r => count(r.settled)],
    ["wins", "Wins", r => count(r.wins)], ["losses", "Losses", r => count(r.losses)],
    ["win_rate_percent", "Win rate", r => percent(r.win_rate_percent)],
    ["average_win", "Average win", r => money(r.average_win)], ["average_loss", "Average loss", r => money(r.average_loss)],
    ["largest_loss", "Largest loss", r => money(r.largest_loss)],
    ["max_drawdown", "Worst drop", r => money(r.max_drawdown)], ["max_drawdown_percent", "Worst drop %", r => percent(r.max_drawdown_percent)],
    ["fees", "Fees", r => money(r.fees)], ["qualified", "Qualified", r => count(r.qualified)],
    ["entered", "Bought", r => count(r.entered)], ["partial", "Partly filled", r => count(r.partial)],
    ["missed", "Missed", r => count(r.missed)], ["budget_too_small", "Budget too small", r => count(r.budget_too_small)],
    ["open", "Open", r => count(r.open)], ["at_risk", "At risk", r => money(r.at_risk)],
    ["available", "Available cash", r => money(r.available)], ["status", "Status", r => STATUS[r.status] || "Unknown"],
  ];
  const figure = (r, key) => key === "status" ? RANK.indexOf(r.status) : known(r[key]) ? Number(r[key]) : null;
  function sorted(list) {
    const {sort, down} = chosen;
    return [...list].sort((a, b) => {
      const x = figure(a, sort), y = figure(b, sort);
      // An unknown figure goes last in both directions. It is never treated as zero.
      if ((x === null) !== (y === null)) return x === null ? 1 : -1;
      return (down ? y - x : x - y) || a.gap - b.gap || a.percent - b.percent;
    });
  }
  function order(key) {
    chosen.down = chosen.sort === key ? !chosen.down : true;
    chosen.sort = key;
    render();
  }
  function matrix(parent, list) {
    const shares = [...new Set(list.map(r => r.percent))].sort((a, b) => a - b);
    const {head, body} = table(parent, "Return by gap and share of cash");
    put(head, "th", "Return so far", {scope: "col"});
    for (const share of shares) put(head, "th", share + "% of cash", {scope: "col"});
    for (const gap of [...new Set(list.map(r => r.gap))].sort((a, b) => a - b)) {
      const line = put(body, "tr");
      put(line, "th", "$" + gap + " gap", {scope: "row"});
      for (const share of shares) {
        const r = list.find(x => x.gap === gap && x.percent === share);
        put(line, "td", !r || !r.settled ? "—" : percent(r.roi_percent),
          {"data-label": share + "% of cash", class: r?.settled ? tone(r.roi_percent) : ""});
      }
    }
  }
  function comparison(out) {
    const mode = chosen.mode, list = rows(mode);
    const box = card(out, "How do the 20 combinations compare? " + NAMES[mode]);
    if (!list.length) return void put(box, "p", "No figures yet. " + (mode === "forward" ? "The first ones follow the first full game after setup." : "The replay fills this in as it works through the recorded games."));
    matrix(box, list);
    put(box, "p", "Select a heading to sort. Select it again to reverse. Select a combination to see its games. A dash means there is nothing to measure yet.");
    const bar = put(box, "div", null, {class: "favorites-sort"});
    const pick = put(put(bar, "label", "Sort by"), "select", null, {id: "favorites-sort"});
    for (const [key, title] of COLUMNS) pick.append(new Option(title, key));
    pick.value = chosen.sort;
    pick.addEventListener("change", () => { chosen.sort = pick.value; chosen.down = true; render(); });
    put(bar, "button", chosen.down ? "Highest first" : "Lowest first", {type: "button", id: "favorites-direction"})
      .addEventListener("click", () => order(chosen.sort));
    const {head, body} = table(box, "Sortable results, " + NAMES[mode]);
    put(head, "th", "Combination", {scope: "col"});
    for (const [key, title] of COLUMNS) {
      const cell = put(head, "th", null, {scope: "col", "aria-sort": key === chosen.sort ? (chosen.down ? "descending" : "ascending") : null});
      put(cell, "button", title + (key === chosen.sort ? (chosen.down ? " ↓" : " ↑") : ""), {type: "button", id: "favorites-by-" + key})
        .addEventListener("click", () => order(key));
    }
    for (const r of sorted(list)) {
      const line = put(body, "tr", null, {"data-key": r.key, "data-chosen": r.key === chosen.key ? "true" : null});
      const name = put(line, "th", null, {scope: "row"});
      put(name, "button", r.name, {type: "button", id: "favorites-open-" + r.key, "aria-expanded": String(r.key === chosen.key), "aria-controls": "favorites-detail"})
        .addEventListener("click", () => {
          chosen.key = chosen.key === r.key ? "" : r.key;
          render();
          loadDetail();
        });
      if (!enough(r)) put(name, "small", "Too few settled games to rank");
      for (const [key, title, show, signed] of COLUMNS) put(line, "td", show(r), {"data-label": title, class: signed ? tone(signed(r)) : ""});
    }
  }

  // --- One combination ---
  function chart(parent, d) {
    const line = [Number(d.start), ...d.curve.map(p => Number(p[1]))];
    const low = Math.min(...line), high = Math.max(...line), room = (high - low) * .08 || 1;
    const x = i => 1000 * i / (line.length - 1), y = v => 200 - 200 * (v - low + room) / (high - low + 2 * room);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const shape = (tag, attributes) => {
      const node = document.createElementNS(svg.namespaceURI, tag);
      for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, v);
      svg.append(node);
    };
    for (const [k, v] of Object.entries({viewBox: "0 0 1000 200", preserveAspectRatio: "none", class: "favorites-chart", role: "img",
      "aria-label": "Balance after each settled game, from " + money(line[0]) + " to " + money(line.at(-1)) +
        ". Lowest " + money(low) + ", highest " + money(high) + "."})) svg.setAttribute(k, v);
    shape("line", {x1: 0, x2: 1000, y1: y(line[0]), y2: y(line[0])});
    shape("polyline", {points: line.map((v, i) => x(i).toFixed(1) + "," + y(v).toFixed(1)).join(" ")});
    parent.append(svg);
    const ends = put(parent, "div", null, {class: "favorites-ends"});
    put(ends, "small", "Balance by settled game · dashed line is the $100 start");
    put(ends, "small", "Low " + money(low) + " · high " + money(high) + " · now " + money(line.at(-1)));
  }
  function outcome(g) {
    if (g.state === "missed") return "Missed · " + reason(g.reason);
    if (g.state === "settled") return Number(g.payout) > 0 ? "Won" : "Lost";
    return STATES[g.state] || "Unknown";
  }
  function single(out) {
    const row = rows(chosen.mode).find(r => r.key === chosen.key);
    if (!row) return;
    const box = card(out, row.name + " · " + NAMES[chosen.mode]);
    const missed = Object.entries(row.missed_reasons || {}).map(([code, n]) => reason(code) + " (" + count(n) + ")").join(" · ");
    put(box, "p", row.status === "bankrupt" ? "Bankrupt since " + when(row.bankrupt_since) + ". No cash is left and nothing is waiting for a result." :
      row.status === "budget_too_small" ? "The latest opportunity was skipped because its share of " + money(row.available) + " could not buy one contract. The wallet keeps trying." :
      "Qualified in " + games(row.qualified) + " and bought in " + count(row.entered) + ".");
    if (missed) put(box, "p", "Missed · " + missed);
    if (!detail) return void put(box, "p", wanted ? "Loading its games…" : "Its games could not be loaded. Retrying automatically.");
    if (detail.curve.length) chart(box, detail);
    if (!detail.rows.length) return void put(box, "p", "No game has qualified yet.");
    put(box, "p", "Newest " + count(detail.rows.length) + " of " + games(detail.total) + " that qualified, newest first.");
    const heads = ["Pick", "Bitcoin gap", "Budget", "Highest price", "Asked for", "Bought", "Cost with fees", "Fees", "Outcome", "Net"];
    const {head, body} = table(box, "Games for " + row.name);
    put(head, "th", "Game closed", {scope: "col"});
    for (const title of heads) put(head, "th", title, {scope: "col", class: title === "Outcome" ? "favorites-words" : ""});
    for (const g of detail.rows) {
      const line = put(body, "tr");
      put(line, "th", when(g.closed), {scope: "row"});
      const cells = [g.side === "yes" ? "↗ Up" : "↘ Down", gain(g.gap), money(g.budget), cents(g.limit_price), count(g.requested),
        count(g.quantity), money(g.cost), money(g.fees), outcome(g), gain(g.net)];
      cells.forEach((text, i) => put(line, "td", text, {"data-label": heads[i],
        class: heads[i] === "Net" ? tone(g.net) : heads[i] === "Outcome" ? "favorites-words" : ""}));
    }
  }

  // --- Coverage ---
  function coverage(out) {
    const c = data[chosen.mode]?.coverage;
    const box = card(out, "Which games are counted? " + NAMES[chosen.mode]);
    if (!c?.expected) return void put(box, "p", "No game has been counted yet.");
    put(box, "p", when(c.first) + " to " + when(c.last) + ". Every quarter hour in that span is counted once.");
    const grid = put(box, "div", null, {class: "lab-metrics"});
    for (const [title, value, note] of [
      ["Judged", c.evaluated, percent(100 * c.evaluated / c.expected) + " of quarter hours. The signal and prices were clear."],
      ["No reliable price", c.unpriced, "The signal was known, but no order could be checked. Qualifying wallets count a miss."],
      ["Left out", c.excluded, "The signal itself could not be established."],
      ["No market record", c.missing, "Nothing was recorded for that quarter hour."]]) {
      const item = put(grid, "div");
      put(item, "span", title);
      put(item, "strong", count(value));
      put(item, "small", note);
    }
    const why = [...Object.entries(c.unpriced_reasons || {}), ...Object.entries(c.excluded_reasons || {})].sort((a, b) => b[1] - a[1]);
    if (why.length) {
      put(box, "p", "Why games were lost");
      const list = put(box, "ul");
      for (const [code, n] of why) put(list, "li", reason(code) + " · " + games(n));
    }
    put(box, "p", "Lost games are never counted as a win, a loss or $0. They are not random. Fast markets may be missing more often.");
  }

  // --- Loading ---
  function render() {
    const status = failure ? failure + (data ? " The figures below may be out of date." : "") :
      data ? (data.forward?.online || data.history?.online ? "Up to date. Refreshes by itself while this page is open." :
        data.forward || data.history ? "Out of date. The paper service has stopped reporting. The last figures are shown." :
        "Waiting for the first results. Nothing needs to be switched on.") : "Loading…";
    // Screen readers announce this line, so touch it only when it says something new.
    if (el("status").textContent !== status) el("status").textContent = status;
    if (!data) return;
    for (const button of el("views").children) button.setAttribute("aria-pressed", String(button.dataset.mode === chosen.mode));
    const figures = mode => data[mode] && [data[mode].computed_at, data[mode].coverage, data[mode].recipes];
    draw("glance", [data.forward, data.history], glance);
    draw("both", [figures("forward"), figures("history")], both);
    draw("table", [figures(chosen.mode), chosen], comparison);
    draw("detail", [chosen.mode, chosen.key, figures(chosen.mode), detail, wanted], single);
    draw("coverage", [chosen.mode, figures(chosen.mode)], coverage);
  }
  async function get(path) {
    const reply = await fetch(route + path, {credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout?.(10000)});
    if (reply.status === 401) location.assign("/login");
    if (!reply.ok) throw new Error("Unavailable");
    return reply;
  }
  let have = "";
  async function loadDetail() {
    const target = chosen.key && chosen.mode + "/" + chosen.key;
    const mark = target + "@" + data?.[chosen.mode]?.computed_at;
    if (!target) { detail = null; have = wanted = ""; return render(); }
    if (have === mark || wanted === mark) return;
    // Another combination's games never stay under a new heading.
    if (!have.startsWith(target + "@")) detail = null;
    wanted = mark;
    render();
    try {
      const found = await (await get("/" + target)).json();
      if (wanted !== mark) return;
      if (!Array.isArray(found.rows) || !Array.isArray(found.curve)) throw new Error("Unexpected report");
      detail = found;
      have = mark;
    } catch {
      // The next refresh tries again. Games already on the page stay.
    }
    if (wanted === mark) wanted = "";
    render();
  }
  async function refresh() {
    if (busy || document.hidden || location.hash !== "#favorites") return;
    busy = true;
    try {
      const next = await (await get("")).json();
      if (next.mode !== "paper" || !next.reasons) throw new Error("Unexpected report");
      data = next;
      failure = "";
      // Decide the first view once. New games count more, so show them as soon as any has settled.
      chosen.mode ||= rows("forward").some(r => r.settled) || !data.history ? "forward" : "history";
    } catch {
      failure = "The results could not be loaded. Retrying automatically.";
    } finally { busy = false; }
    render();
    if (data && chosen.key) loadDetail();
  }
  el("views").addEventListener("click", event => {
    const mode = event.target.closest("button")?.dataset.mode;
    if (!mode || mode === chosen.mode) return;
    chosen.mode = mode;
    render();
    if (chosen.key) loadDetail();
  });
  el("copy").addEventListener("click", async () => {
    const note = el("copied"), manual = el("manual");
    note.textContent = "Preparing…";
    manual.hidden = true;
    let text = "";
    try {
      text = await (await get("/evidence")).text();
    } catch {
      note.textContent = "The evidence pack is not available yet. Try again after the first results.";
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      note.textContent = "Copied. Paste it into the AI analyst of your choice. Nothing was sent.";
    } catch {
      // Some browsers refuse clipboard access. Offer the same text to copy by hand.
      el("text").value = text;
      manual.hidden = false;
      el("text").focus();
      el("text").select();
      note.textContent = "Your browser did not allow copying. The text is ready below.";
    }
  });
  addEventListener("hashchange", refresh);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 15000);
  refresh();
})();
