"use strict";

const recipeNames = {
  exp_000_public_collection_and_friction_audit: "Collect prices and fees",
  exp_001_fixed_single_entry_3pct_baseline: "Buy the first eligible price",
  exp_002_multi_roundtrip_cooldown_candidate: "Try again after a break",
  exp_002_subpenny_calm_theta_all_window: "Quiet market · Original (minutes 3–14)",
  exp_003_subpenny_calm_theta_late_selective: "Quiet market · More buyers needed (minutes 8–14)",
  exp_004_brti_fair_value_settlement_hold: "Last-minute check",
  baseline_250ms_full_depth: "Quarter-second delay",
  stress_1500ms_latency: "1.5-second delay",
  stress_2500ms_50pct_depth: "2.5 seconds, half the orders available",
  zone_coinflip_045_065: "Close race · 45–65¢",
  zone_cent_fav_070_089: "Likely winner · 70–89¢",
  zone_subpenny_unfiltered_0905_0958: "Strong favorite · 90.5–95.8¢, even in a fast market",
};

(() => {
  const el = (id) => document.getElementById(id);
  const cash = (n) => Number(n).toLocaleString("en-US", {style: "currency", currency: "USD"});
  const local = (utc) => new Date(utc).toLocaleString("en-US", {month:"short", day:"numeric", hour:"numeric", minute:"2-digit", timeZoneName:"short"});
  const states = {
    waiting: "Waiting for prices", watching: "Watching prices", next_round: "Starts next round",
    low_cash: "Too little cash for this order", buying: "Trying to buy", holding: "Bought",
    selling: "Trying to sell", closed: "Trade finished", cancelled_unfilled: "Order did not fill",
    unknown_price: "Price at arrival unknown", error: "Practice account unavailable this round",
    no_room: "Waiting for a price that leaves room for the goal",
  };
  const exits = {market_settlement: "Round ended", loss_stop: "Tried to limit loss", time_deadline: "Time ran out"};
  const guides = {
    combined: "The first five accounts, 25 recipe tests and seven order timing tests started at different times. Compare starting cash and days traded alongside profit.",
    execution: "Version 2 starts seven accounts together. The original allows up to 4½ seconds to fill an order. The others try once against the last known prices at arrival and cancel the rest. A break in the feed can leave the price unknown. These are simulations. They never send orders to Kalshi.",
    first: "The first five accounts keep their original start dates and balances. Choose a new test above to compare different ways to sell.",
    goals: "How much should we aim to earn after fees? Each test skips prices where its goal is out of reach. A higher goal can mean fewer trades.",
    time: "Would it pay to wait? These five tests have no profit goal. The original 3% recipe is shown for comparison.",
    loss: "Every recipe here aims for 3%. We change when it tries to cut a loss. A fast price drop can cost more than the chosen limit.",
    lower: "At the usual 90.5–95.8¢ price, fees leave too little room for 10%. These tests buy at 85–89¢ and allow a one-cent gap between buyers and sellers. Compare them with each other.",
    fills: "What if orders take longer or only half the contracts are available? Each test changes one thing about the original 3% recipe.",
    size: "Four new $100 accounts wait for the same buying opportunity. They buy different amounts. A smaller order puts less of the account at risk. No account gets a refill.",
    all: "These tests started together. Several may buy in the same round, so their wins can overlap. Check the biggest drop as well as profit.",
  };
  const group = el("quiet-group");
  const choice = el("quiet-choice");
  let accounts = [], pending = false;

  function rules(a) {
    if (a.hold) return "Wait for Kalshi’s result, even if the price drops.";
    if (!a.group) return "Try to sell after earning 3% or losing 20%, after five minutes, or with 15 seconds left. The sale price can change.";
    const triggers = [];
    if (a.target != null) triggers.push("a " + Number(a.target) + "% gain after fees");
    if (a.stop != null) triggers.push("a " + Number(a.stop) + "% loss");
    if (a.minutes) triggers.push(Number(a.minutes) + (a.minutes === 1 ? " minute" : " minutes") + " after buying", "15 seconds left");
    if (!a.minutes) return "Wait for the result unless the trade loses " + Number(a.stop) + "%. Then try to sell.";
    return "Try to sell as soon as one of these happens — " + triggers.join(", ") + ".";
  }

  function soloNote(summary, who) {
    if (!summary || !summary.count) return "";
    const rounds = n => Number(n) + (Number(n) === 1 ? " round" : " rounds");
    const reasons = {cash: "too little cash", recheck: "a changed signal", other: "other or unknown reasons"};
    const skipped = Object.keys(reasons).filter(k => summary.reasons[k]).map(k => {
      const part = summary.reasons[k];
      return reasons[k] + " (" + rounds(part.count) + ", " + cash(part.net) + ")";
    });
    return "<p>Only " + who + " tried to buy in " + rounds(summary.count) +
      ". The net result was " + cash(summary.net) + ". The other account skipped due to " +
      skipped.join(", ") + ".</p>";
  }

  function comparisonNote(a) {
    if (!a.group) return "";
    const benchmark = a.group === "lower" ? "the lower-price 3% recipe" :
      a.group === "size" ? "the 100-contract test" : "the original 3% recipe";
    const stats = a.trades ? "Worst trade " + cash(a.worst) + ". " +
      (a.hits == null ? "" : Number(a.hits) + " of " + Number(a.trades) + " finished trades earned at least " + Number(a.target) + "%. ") : "";
    const sameTime = a.group === "execution" ? " Prices, order times and amounts can differ." : " Both orders were placed at the same time.";
    const paired = soloNote(a.control_only, benchmark) + soloNote(a.own_only, "this recipe") +
      (a.paired && a.key !== a.reference ?
      `<p>Both tried to buy on the same side in ${Number(a.paired)} finished rounds.${sameTime}
      This recipe made ${cash(a.paired_net)} and missed ${Number(a.paired_misses)} orders.
      For ${benchmark}, the total was ${cash(a.control_net)} with ${Number(a.control_misses)} missed.
      Missed orders count as $0. Different sizes put different amounts at risk.</p>` : "");
    if (a.group === "size") return "<p>" + stats + "Compare the cash left and how many trades each $100 account can afford.</p>" + paired;
    if (a.group === "execution") {
      const timing = a.immediate ? (a.check_ms ?
        "Wait 1¼ seconds for account checks, then check the price again. Allow ¼ second for the order." :
        "Allow ¼ second for the order with no extra account checks.") :
        "Same starting time as these tests, using the original practice order rules.";
      const gaps = a.unknown_buys || a.unknown_sales ? "<p>The price at arrival was unknown for " +
        Number(a.unknown_buys) + " buys and " + Number(a.unknown_sales) +
        " sales. These rounds are excluded from comparisons. Account totals assume no fill for these orders.</p>" : "";
      return "<p>" + stats + timing + (a.immediate ? " Sales allow ¼ second without the buy checks." : "") +
        " Actual delays and prices can differ.</p>" + gaps + paired;
    }
    const match = a.key === a.reference ? "This is the 3% comparison for this price range." :
      a.matched ? "Across " + Number(a.matched) + " matching purchases, this recipe earned " +
        (Number(a.difference) === 0 ? "the same as " : cash(Math.abs(Number(a.difference))) + (Number(a.difference) > 0 ? " more than " : " less than ")) + benchmark + "." :
        "No matching purchases have finished in both this recipe and " + benchmark + " yet.";
    return "<p>" + stats + match + " Matches use the same round, side, order time, quantity and cost.</p>" + paired;
  }

  function labelRows(container) {
    const table = container.querySelector("table");
    if (!table) return;
    const labels = [...table.tHead.rows[0].cells].map(c => c.textContent);
    for (const row of table.tBodies[0].rows) {
      [...row.cells].forEach((cell, i) => { cell.dataset.label = labels[i]; });
    }
  }

  function navigate() {
    const links = [...document.querySelectorAll(".page-nav a")];
    const active = links.find(link => link.hash === location.hash) || links[0];
    links.forEach(link => {
      const section = el(link.hash.slice(1));
      section.hidden = link !== active;
      if (link === active) {
        link.setAttribute("aria-current", "page");
        if (section.id === "details") section.open = true;
      } else link.removeAttribute("aria-current");
    });
    if (active.hash === "#recipes") refreshPractice();
  }
  function detail() {
    const a = accounts.find(x => x.key === choice.value);
    if (!a) return;
    const band = a.group === "lower" ? "85–89¢" : "90.5–95.8¢";
    const extra = a.group === "fills" ? (a.depth === 50 ? " Assume only half the listed contracts are available." :
      " Wait 1.5 seconds for each order instead of a quarter of a second.") : "";
    const rows = a.recent.map(t => `<tr><td>${escapeHtml(local(t.closed))}</td>
      <td>${t.side === "yes" ? "Up or tied" : "Down"}</td><td>${Number(t.size)}</td><td>${cash(t.cost)}</td>
      <td>${escapeHtml(String(t.reason).startsWith("target_") ? "Tried for " + Number(a.target ?? 3) + "%" : exits[t.reason] || "Finished")}</td><td>${cash(t.fees)}</td>
      <td class="${pnlClass(t.net)}">${cash(t.net)}</td></tr>`).join("");
    el("quiet-detail").innerHTML = `
      <p>In minutes ${Number(a.start_minute)}–14, look for a calm market and a likely winner priced at ${band}.
      Try to buy ${Number(a.quantity ?? 100)} contracts once per round. ${rules(a)}${extra}</p>
      ${comparisonNote(a)}
      <p class="muted">Started ${escapeHtml(local(a.since))} with ${cash(a.start)}. ${cash(a.available)} available now.
      ${cash(a.at_risk ?? 0)} still at risk in open trades. ${cash(a.reserved ?? 0)} set aside for pending purchases.
      ${a.cash_skips == null ? "" : "Since tracking began, " + Number(a.cash_skips) + " rounds were skipped for lack of cash."}
      ${a.recheck_skips == null || !a.check_ms ? "" : "In " + Number(a.recheck_skips) + " rounds a price check failed and no purchase was attempted."}
      ${Number(a.attempts)} orders to buy · ${Number(a.unfilled)} missed · ${Number(a.open)} still open.
      Biggest drop from a previous high was ${cash(a.drawdown)}. Fees on finished trades totaled ${cash(a.fees)}.
      ${Number(a.days)} days with finished trades.</p>
      ${rows ? `<h3>Last 10 finished trades</h3><table><thead><tr><th>Finished</th><th>Prediction</th><th>Contracts</th>
      <th>Paid</th><th>Why it ended</th><th>Fees</th><th>Profit after fees</th></tr></thead><tbody>${rows}</tbody></table>` :
      "<p>No finished trades yet. Waiting costs nothing.</p>"}`;
    labelRows(el("quiet-detail"));
  }

  async function readReport(path) {
    try {
      const res = await fetch(path, {cache:"no-store", credentials:"same-origin", signal:AbortSignal.timeout?.(8000)});
      if (res.status === 401) return {signedOut:true};
      if (!res.ok) return null;
      const data = await res.json();
      data.serverTime = Date.parse(res.headers.get("Date")) || Date.now();
      return Array.isArray(data.accounts) ? data : null;
    } catch {
      // The other report can still be shown while this one is unavailable.
      return null;
    }
  }

  function reportHealth(h) {
    if (!h?.since) return h?.unavailable ? "Price history is temporarily unavailable. Practice continues." : "";
    return `This round had ${Number(h.samples)} usable prices, ${Number(h.delayed)} late or mistimed updates, ${Number(h.gaps)} data gaps and ${Number(h.reconnects)} reconnects. ` +
      `Longest wait for a usable price was ${Number(h.longest_pause)} seconds. ` +
      `${Number(h.affected)} of the last ${Number(h.recent_rounds)} observed rounds had an interruption, a wait over 1½ seconds or incomplete data. ` +
      (h.partial ? "Only part of this round was recorded. " : "") + "Tracking since " + local(h.since) + ".";
  }

  const sort = el("quiet-sort");
  function orderRows(mode, recent) {
    const note = el("quiet-sort-note");
    const hours = Number(mode);
    const valid = recent && recent.serverTime - Date.parse(recent.at) < 150000 && recent.serverTime >= Date.parse(recent.at) - 5000;
    const value = a => {
      if (hours) {
        const r = valid && recent.rows?.[a.key]?.[mode];
        return r?.known ? Number(r.net) : -Infinity;
      }
      if (!Number(a.trades)) return mode === "fee" || mode === "drop" ? -Infinity : 0;
      return {net:Number(a.net), drop:-Number(a.drawdown), fee:-Number(a.fees) / a.trades, trades:Number(a.trades)}[mode];
    };
    if (mode !== "original") accounts.sort((a,b) => (mode === "name" ? 0 : value(b)-value(a)) || a.name.localeCompare(b.name));
    note.textContent = hours && !valid ? "Recent results are unavailable. Showing all-time figures in name order." :
      (hours ? "Finished trades in rounds ending through " + local(recent.through) + ". Other columns cover each account’s lifetime. " : "") +
      "These accounts have different budgets, order sizes and start dates. Open Fair tests to compare equal starts.";
    if (!hours || !valid) return null;
    return a => {
      const row = recent.rows?.[a.key]?.[mode];
      return row?.known ? cash(row.net) + " · " + Number(row.count) + (row.count === 1 ? " trade" : " trades") : "No confirmed result";
    };
  }
  async function refreshPractice() {
    if (el("recipes").hidden || pending) return;
    pending = true;
    const selected = group.value;
    const mode = sort.value;
    const first = selected === "first";
    const combined = selected === "combined";
    el("quiet-guide").textContent = guides[selected];
    try {
      const [original, tests, recentNet] = await Promise.all([
        first || combined ? readReport("/api/practice") : null,
        first ? null : readReport("/api/practice/comparisons"),
        Number(mode) ? fetch("/api/practice/lab/recent", {cache:"no-store", signal:AbortSignal.timeout?.(8000)})
          .then(async r => r.ok ? {...await r.json(), serverTime:Date.parse(r.headers.get("Date")) || Date.now()} : null).catch(() => null) : null,
      ]);
      if (original?.signedOut || tests?.signedOut) return location.assign("/login");
      if (group.value !== selected) return;
      if (!original && !tests) throw new Error("Practice reports unavailable");
      const data = first ? original : tests;
      const execution = tests?.execution_version === 2 && Array.isArray(tests.execution) ? tests.execution : [];
      if (selected === "execution" && tests.execution_version !== 2) {
        accounts = [];
        choice.replaceChildren();
        el("quiet-results").textContent = "Waiting for the version 2 practice accounts.";
        el("quiet-detail").replaceChildren();
        el("quiet-health").textContent = "";
        setPill("quiet-status", "Waiting for updated results", "warn");
        return;
      }
      const recent = report => report?.serverTime - Date.parse(report?.as_of) < 30000;
      const fresh = report => recent(report) && report.serverTime - Date.parse(report.last_quote) < 4000;
      if (combined) {
        // Use the full lists once. Individual filters can include the same reference recipe.
        const originals = original?.accounts || [];
        const comparisons = tests?.accounts || [];
        accounts = [...originals, ...comparisons, ...execution];
        const complete = originals.length === 5 && comparisons.length === 25 && execution.length === 7;
        const live = complete && fresh(original) && fresh(tests) && original.ticker === tests.ticker;
        const updated = report => report?.as_of ? "updated " + local(report.as_of) : "awaiting results";
        const times = updated(original) === updated(tests) ? "Both reports " + updated(original) :
          `First five ${updated(original)}. Comparisons and order timing ${updated(tests)}`;
        el("quiet-health").textContent = `Showing ${accounts.length} of 37 accounts. ${times}.`;
        setPill("quiet-status", !complete ? "Waiting for more accounts" : live ? "Prices are live" :
          recent(original) && recent(tests) ? "Waiting for fresh prices" : "Some results are offline", live ? "good" : "warn");
      } else {
        accounts = selected === "execution" ? execution : data.accounts.filter(a => first || selected === "all" || a.group === selected ||
          (["time", "loss", "fills"].includes(selected) && a.key === "goal_3"));
        el("quiet-health").textContent = reportHealth(data.quality);
        setPill("quiet-status", fresh(data) ? "Prices are live" : recent(data) ? "Waiting for fresh prices" : "Results are offline", fresh(data) ? "good" : "warn");
      }
      if (!accounts.length) {
        el("quiet-results").textContent = "No practice results are available yet.";
        el("quiet-detail").replaceChildren();
        choice.replaceChildren();
        return;
      }
      if (mode !== sort.value) return;
      const period = orderRows(mode, recentNet);
      if (accounts.map(a => a.key).join() !== [...choice.options].map(o => o.value).join()) {
        const before = choice.value;
        choice.replaceChildren(...accounts.map(a => new Option(a.name, a.key)));
        if (accounts.some(a => a.key === before)) choice.value = before;
      }
      const columns = combined ? "<th>Started with</th><th>Days traded</th>" :
        first ? "<th>Buy during</th><th>When to sell</th>" : "<th>Profit goal</th><th>Try to sell if down</th>";
      el("quiet-results").innerHTML = `<table class="practice-table">
        <thead><tr><th>Recipe</th>${period ? "<th>After fees · " + Number(mode) + "h</th>" : ""}${columns}<th>Cash</th><th>At risk</th><th>Missed buys</th><th>Finished</th>
        <th>Wins / losses</th><th>Profit after fees</th><th>${first ? "Days traded" : "Biggest drop"}</th><th>Now</th></tr></thead>
        <tbody>${accounts.map(a=>`<tr><td>${escapeHtml(a.name)}</td>
          ${period ? "<td>" + escapeHtml(period(a)) + "</td>" : ""}
          ${combined ? `<td>${cash(a.start)}</td><td>${Number(a.days)}</td>` :
            first ? `<td>Minutes ${Number(a.start_minute)}–14</td><td>${a.hold ? "Wait for the result" : "Aim for 3%"}</td>` :
            `<td>${a.target == null ? "None" : Number(a.target) + "%"}</td><td>${a.stop == null ? "No limit" : Number(a.stop) + "%"}</td>`}
          <td>${cash(a.cash)}</td><td>${cash(a.at_risk ?? 0)}</td><td>${Number(a.unfilled)}</td><td>${Number(a.trades)}</td>
          <td>${Number(a.wins)} / ${Number(a.losses)}</td><td class="${pnlClass(a.net)}">${cash(a.net)}</td>
          <td>${first ? Number(a.days) : cash(a.drawdown)}</td><td>${fresh(a.group ? tests : original) ? escapeHtml(states[a.state] || "Waiting") : "Waiting for prices"}</td></tr>`).join("")}</tbody>
      </table><p class="muted">${combined ? "Days traded counts UTC dates when a finished trade began. Biggest drop measures the decline from the best result after fees." :
        selected === "execution" ? "Four accounts start with $100 each. The other three start with $2,000 each." :
        first ? "Four recipes start with $2,000 each. The $100 account tries the original recipe with less money." :
        "The four size tests start with $100 each. Other new tests start with $2,000. The biggest drop measures how far finished trades fell from their best total."}
      At risk is what you could still lose on open trades after any sales. Missed buys count confirmed misses only.
      Profit only counts finished trades. Compare after 30 days of trading.
      ${combined ? "" : "Last update " + escapeHtml(local(data.as_of)) + "."}</p>`;
      labelRows(el("quiet-results"));
      detail();
    } catch {
      if (group.value !== selected) return;
      accounts = [];
      el("quiet-health").textContent = "";
      choice.replaceChildren();
      setPill("quiet-status", "Cannot update results", "warn");
      el("quiet-results").textContent = "Results could not be loaded. Retrying in five seconds.";
      el("quiet-detail").replaceChildren();
    } finally {
      pending = false;
      if (group.value !== selected || mode !== sort.value) refreshPractice();
    }
  }
  sort.addEventListener("change", refreshPractice);
  group.addEventListener("change", () => {
    el("quiet-health").textContent = "";
    choice.replaceChildren();
    accounts = [];
    el("quiet-detail").replaceChildren();
    el("quiet-results").textContent = "Loading accounts…";
    refreshPractice();
  });
  choice.addEventListener("change", detail);
  window.addEventListener("hashchange", navigate);
  window.addEventListener("DOMContentLoaded", navigate);
  setInterval(refreshPractice, 5000);
})();
