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
  const local = (utc) => new Date(utc).toLocaleString("en-US", {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"});
  const states = {
    waiting: "Waiting for prices", watching: "Watching prices", next_round: "Starts next round",
    low_cash: "Too little cash for 100 contracts", buying: "Trying to buy", holding: "Bought",
    selling: "Trying to sell", closed: "Trade finished", cancelled_unfilled: "Order did not fill",
  };
  const exits = {market_settlement: "Round ended", target_3pct: "Tried for 3%", loss_stop: "Tried to limit loss", time_deadline: "Time ran out"};
  const choice = el("quiet-choice");
  let accounts = [], pending = false;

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
    const rule = a.hold ? "Keep the contracts until Kalshi declares the winner." :
      "Try to sell after earning 3% or losing 20%. Also try to sell after five minutes or with 15 seconds left, whichever comes first. The sale price can change.";
    const rows = a.recent.map(t => `<tr><td>${escapeHtml(local(t.closed))}</td>
      <td>${t.side === "yes" ? "Up or tied" : "Down"}</td><td>${Number(t.size)}</td><td>${cash(t.cost)}</td>
      <td>${escapeHtml(exits[t.reason] || "Finished")}</td><td>${cash(t.fees)}</td>
      <td class="${pnlClass(t.net)}">${cash(t.net)}</td></tr>`).join("");
    el("quiet-detail").innerHTML = `
      <p>In minutes ${Number(a.start_minute)}–14, look for a calm market and a likely winner priced at 90.5–95.8¢.
      Try to buy 100 contracts once per round. ${rule}</p>
      <p class="muted">Started ${escapeHtml(local(a.since))} with ${cash(a.start)}. ${cash(a.available)} available now.
      ${Number(a.attempts)} orders to buy · ${Number(a.unfilled)} missed · ${Number(a.open)} still open.
      Biggest drop from a previous high was ${cash(a.drawdown)}. Fees on finished trades totaled ${cash(a.fees)}.</p>
      ${rows ? `<h3>Last 10 finished trades</h3><table><thead><tr><th>Finished</th><th>Prediction</th><th>Contracts</th>
      <th>Paid</th><th>Why it ended</th><th>Fees</th><th>Profit after fees</th></tr></thead><tbody>${rows}</tbody></table>` :
      "<p>No finished trades yet. Waiting costs nothing.</p>"}`;
    labelRows(el("quiet-detail"));
  }

  async function refreshPractice() {
    if (el("recipes").hidden || pending) return;
    pending = true;
    try {
      const res = await fetch("/api/practice", {cache:"no-store", credentials:"same-origin"});
      if (res.status === 401) return location.assign("/login");
      if (!res.ok) throw new Error();
      const data = await res.json();
      accounts = data.accounts;
      const healthy = data.as_of && Date.now() - Date.parse(data.as_of) < 30000;
      const fresh = healthy && data.last_quote && Date.now() - Date.parse(data.last_quote) < 10000;
      setPill("quiet-status", fresh ? "Prices are live" : healthy ? "Waiting for fresh prices" : "Results are offline", fresh ? "good" : "warn");
      if (!accounts.length) {
        el("quiet-results").textContent = "No practice results are available yet.";
        el("quiet-detail").replaceChildren();
        choice.replaceChildren();
        return;
      }
      if (accounts.map(a => a.key).join() !== [...choice.options].map(o => o.value).join()) {
        const before = choice.value;
        choice.replaceChildren(...accounts.map(a => new Option(a.name, a.key)));
        if (accounts.some(a => a.key === before)) choice.value = before;
      }
      el("quiet-results").innerHTML = `<table class="practice-table">
        <thead><tr><th>Recipe</th><th>Buy during</th><th>When to sell</th><th>Cash</th><th>Finished</th>
        <th>Wins / losses</th><th>Profit after fees</th><th>Days traded</th><th>Now</th></tr></thead>
        <tbody>${accounts.map(a=>`<tr><td>${escapeHtml(a.name)}</td><td>Minutes ${Number(a.start_minute)}–14</td>
          <td>${a.hold ? "Wait for the result" : "Aim for 3%"}</td><td>${cash(a.cash)}</td><td>${Number(a.trades)}</td>
          <td>${Number(a.wins)} / ${Number(a.losses)}</td><td class="${pnlClass(a.net)}">${cash(a.net)}</td>
          <td>${Number(a.days)}</td><td>${fresh ? escapeHtml(states[a.state] || "Waiting") : "Waiting for prices"}</td></tr>`).join("")}</tbody>
      </table><p class="muted">Four recipes start with $2,000 each. The $100 account tries the original recipe with less money.
      Cash changes as soon as we buy. Profit only counts finished trades. Compare after 30 days of trading.
      Last update ${escapeHtml(local(data.as_of))}.</p>`;
      labelRows(el("quiet-results"));
      detail();
    } catch {
      setPill("quiet-status", "Cannot update results", "warn");
      el("quiet-results").textContent = "Results could not be loaded. Retrying in five seconds.";
      el("quiet-detail").replaceChildren();
    } finally {
      pending = false;
    }
  }
  choice.addEventListener("change", detail);
  window.addEventListener("hashchange", navigate);
  window.addEventListener("DOMContentLoaded", navigate);
  setInterval(refreshPractice, 5000);
})();
