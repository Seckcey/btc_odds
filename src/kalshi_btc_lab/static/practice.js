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
  const exits = {market_settlement: "Round ended", time_deadline: "Time ran out", target_3pct: "Tried for 3%"};
  const choice = el("quiet-choice");
  let accounts = [], pending = false;

  const rules = a => a.hold ? "Wait for Kalshi’s result, even if the price drops." :
    "Try to sell after earning 3% after fees, after five minutes, or with 15 seconds left. There is no loss limit.";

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
    const rows = a.recent.map(t => `<tr><td>${escapeHtml(local(t.closed))}</td>
      <td>${t.side === "yes" ? "Up or tied" : "Down"}</td><td>${Number(t.size)}</td><td>${cash(t.cost)}</td>
      <td>${escapeHtml(exits[t.reason] || "Finished")}</td><td>${cash(t.fees)}</td>
      <td class="${pnlClass(t.net)}">${cash(t.net)}</td></tr>`).join("");
    el("quiet-detail").innerHTML = `
      <p>In minutes ${Number(a.start_minute)}–14, look for a calm market and a likely winner priced at 90.5–95.8¢.
      Try to buy 100 contracts once per round. ${rules(a)}</p>
      <p class="muted">Started ${escapeHtml(local(a.since))} with ${cash(a.start)}. ${cash(a.available)} available now.
      ${cash(a.at_risk ?? 0)} still at risk in open trades. ${cash(a.reserved ?? 0)} set aside for pending purchases.
      ${a.cash_skips == null ? "" : "Since tracking began, " + Number(a.cash_skips) + " rounds were skipped for lack of cash."}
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
      "Open Fair tests to compare equal starts.";
    if (!hours || !valid) return null;
    return a => {
      const row = recent.rows?.[a.key]?.[mode];
      return row?.known ? cash(row.net) + " · " + Number(row.count) + (row.count === 1 ? " trade" : " trades") : "No confirmed result";
    };
  }
  async function refreshPractice() {
    if (el("recipes").hidden || pending) return;
    pending = true;
    const mode = sort.value;
    try {
      const [first, second, recentNet] = await Promise.all([
        readReport("/api/practice"), readReport("/api/practice/comparisons"),
        Number(mode) ? fetch("/api/practice/lab/recent", {cache:"no-store", signal:AbortSignal.timeout?.(8000)})
          .then(async r => r.ok ? {...await r.json(), serverTime:Date.parse(r.headers.get("Date")) || Date.now()} : null).catch(() => null) : null,
      ]);
      if (first?.signedOut || second?.signedOut) return location.assign("/login");
      if (!first && !second) throw new Error("Practice reports unavailable");
      const recent = report => report?.serverTime - Date.parse(report?.as_of) < 30000;
      const fresh = report => recent(report) && report.serverTime - Date.parse(report.last_quote) < 4000;
      const live = new Map([first, second].flatMap(report => (report?.accounts || []).map(a => [a.key, fresh(report)])));
      accounts = [...(first?.accounts || []), ...(second?.accounts || [])];
      const updated = report => report?.as_of ? "updated " + local(report.as_of) : "awaiting results";
      const times = updated(first) === updated(second) ? "Both reports " + updated(first) + "." :
        `First report ${updated(first)}. Second report ${updated(second)}.`;
      el("quiet-health").textContent = times + " " + reportHealth((first || second).quality);
      const all = first?.accounts.length && second?.accounts.length;
      const ready = all && fresh(first) && fresh(second);
      setPill("quiet-status", !all ? "Waiting for more accounts" : ready ? "Prices are live" :
        recent(first) && recent(second) ? "Waiting for fresh prices" : "Some results are offline", ready ? "good" : "warn");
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
      el("quiet-results").innerHTML = `<table class="practice-table">
        <thead><tr><th>Recipe</th>${period ? "<th>After fees · " + Number(mode) + "h</th>" : ""}<th>Buy during</th><th>When to sell</th>
        <th>Cash</th><th>At risk</th><th>Missed buys</th><th>Finished</th><th>Wins / losses</th><th>Profit after fees</th>
        <th>Biggest drop</th><th>Days traded</th><th>Now</th></tr></thead>
        <tbody>${accounts.map(a => `<tr><td>${escapeHtml(a.name)}</td>
          ${period ? "<td>" + escapeHtml(period(a)) + "</td>" : ""}
          <td>Minutes ${Number(a.start_minute)}–14</td><td>${a.hold ? "Wait for the result" : "Aim for 3%"}</td>
          <td>${cash(a.cash)}</td><td>${cash(a.at_risk ?? 0)}</td><td>${Number(a.unfilled)}</td><td>${Number(a.trades)}</td>
          <td>${Number(a.wins)} / ${Number(a.losses)}</td><td class="${pnlClass(a.net)}">${cash(a.net)}</td>
          <td>${cash(a.drawdown)}</td><td>${Number(a.days)}</td>
          <td>${live.get(a.key) ? escapeHtml(states[a.state] || "Waiting") : "Waiting for prices"}</td></tr>`).join("")}</tbody>
      </table><p class="muted">Every account started with $2,000. Days traded counts UTC dates when a finished trade began.
      Biggest drop measures the decline from the best result after fees. At risk is what you could still lose on open trades after any sales.
      Missed buys count confirmed misses only. Profit only counts finished trades. Compare after 30 days of trading.</p>`;
      labelRows(el("quiet-results"));
      detail();
    } catch {
      accounts = [];
      el("quiet-health").textContent = "";
      choice.replaceChildren();
      setPill("quiet-status", "Cannot update results", "warn");
      el("quiet-results").textContent = "Results could not be loaded. Retrying in five seconds.";
      el("quiet-detail").replaceChildren();
    } finally {
      pending = false;
      if (mode !== sort.value) refreshPractice();
    }
  }
  sort.addEventListener("change", refreshPractice);
  choice.addEventListener("change", detail);
  window.addEventListener("hashchange", navigate);
  window.addEventListener("DOMContentLoaded", navigate);
  setInterval(refreshPractice, 5000);
})();
