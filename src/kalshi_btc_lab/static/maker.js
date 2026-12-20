/* Independent paper observations; never submits orders or alters practice accounts. */
(() => {
  "use strict";
  const root = document.getElementById("maker-test");
  if (!root) return;
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const put = (parent, tag, cls, text) => parent.appendChild(node(tag, cls, text));
  const numeric = value => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
  const money = value => numeric(value) ? Number(value).toLocaleString("en-US", {style: "currency", currency: "USD"}) : "Unknown";
  const count = value => numeric(value) ? Number(value).toLocaleString("en-US") : "?";
  const counted = (value, singular, plural = singular + "s") => count(value) + " " + (Number(value) === 1 ? singular : plural);
  const date = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString("en-US", {month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "America/Los_Angeles", timeZoneName: "short"}) : "Unknown";
  const tradeoffsText = data => "Missed winners " + count(data.missed_wins) + " · Avoided losses " + count(data.avoided_losses);
  const signed = value => numeric(value) ? (Number(value) > 0 ? "+" : "") + money(value) : "Unknown";
  function tone(el, value) {
    el.dataset.direction = !numeric(value) ? "unknown" : Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : "neutral";
  }
  const heading = put(root, "div", "maker-heading");
  const titleBlock = put(heading, "div", "");
  put(titleBlock, "span", "maker-eyebrow", "PRACTICE · ORDER TIMING");
  put(titleBlock, "h2", "", "Is waiting 10 seconds worth it?").id = "maker-title";
  const status = put(heading, "span", "maker-status", "Loading comparison…");
  status.id = "maker-status";
  status.setAttribute("role", "status");
  put(root, "p", "maker-intro", "Buy immediately, or offer a price and wait up to 10 seconds for a seller. Compare the same buying signal, with both purchases held until the round ends.");
  const summary = put(root, "div", "maker-summary");
  function metric(label, key, description) {
    const box = put(summary, "div", "maker-metric");
    put(box, "span", "maker-label", label);
    const value = put(box, "strong", "", "—");
    value.id = "maker-" + key;
    put(box, "small", "", description);
    return value;
  }
  const delta = metric("Net difference after fees", "delta", "Waiting minus buying immediately. Positive favors waiting; negative favors buying now.");
  const fees = metric("Fees and rounding difference", "fees", "Immediate costs minus waiting costs, including balance rounding. This is not profit.");
  const compared = metric("Finished comparisons", "compared", "Only observations with known results");
  const outcomes = put(root, "p", "maker-outcomes", "Waiting for observations. Unknown results are never treated as zero.");
  outcomes.id = "maker-outcomes";
  const sample = put(root, "p", "maker-outcomes", "Small samples can be misleading. Waiting for finished rounds.");
  sample.id = "maker-sample";
  const exclusions = put(root, "p", "maker-outcomes", "");
  exclusions.id = "maker-exclusions";
  const recipes = put(root, "div", "maker-recipes");
  recipes.id = "maker-recipes";
  const rowNodes = new Map();
  function createRow(key) {
    const card = put(recipes, "article", "maker-recipe");
    card.dataset.makerRecipe = key;
    const head = put(card, "div", "maker-recipe-heading");
    const title = put(head, "h3", "", "");
    const difference = put(head, "strong", "maker-row-delta", "—");
    difference.dataset.makerField = "delta";
    const size = put(card, "p", "maker-muted", "");
    const table = put(card, "table", "maker-table");
    const caption = put(table, "caption", "maker-sr", "Immediate purchase and ten-second waiting results");
    const tr = put(put(table, "thead", ""), "tr", "");
    ["Result", "Buy now", "Wait ≤10s"].forEach(label => put(tr, "th", "", label).scope = "col");
    const body = put(table, "tbody", "");
    const cells = {};
    [["net", "Net after fees"], ["fees", "Fees and rounding"], ["filled", "Buys / compared"], ["partial", "Partial buys"], ["wins", "Winning buys"]].forEach(([field, label]) => {
      const row = put(body, "tr", "");
      put(row, "th", "", label).scope = "row";
      cells[field] = ["now", "wait"].map(arm => {
        const cell = put(row, "td", "", "—");
        cell.dataset.makerField = arm + "-" + field;
        return cell;
      });
    });
    const counts = put(card, "p", "maker-muted", "");
    const tradeoffs = put(card, "p", "maker-tradeoffs", "");
    const details = put(card, "details", "maker-details");
    put(details, "summary", "", "Latest observation & details");
    const latest = put(details, "p", "", "");
    latest.dataset.makerField = "latest";
    const orders = put(details, "p", "", "");
    const reason = put(card, "p", "maker-muted", "");
    reason.dataset.makerField = "reason";
    put(details, "p", "maker-muted", "Buys include partial fills. Winning buys earned money after fees. Each total includes trading fees and balance rounding. A missed buy contributes $0. Feed gaps and other unknowns are excluded from finished comparisons.");
    return {card, title, caption, difference, size, cells, counts, tradeoffs, latest, orders, reason};
  }
  const ranges = put(root, "details", "maker-details maker-method");
  put(ranges, "summary", "", "Does a shorter wait or a different place in line change the result?");
  put(ranges, "p", "maker-muted", "All six estimates use the same new signals with complete prices. Front means nobody ahead. Visible uses the changing line. Fixed keeps everyone originally ahead until trades or crossing sellers clear the line. These are possibilities, not guaranteed fills.");
  const rangesBody = put(ranges, "div", "lab-range");
  const method = put(root, "details", "maker-details maker-method");
  method.id = "maker-method";
  put(method, "summary", "", "How this test works · assumptions and limits");
  put(method, "p", "", "Use one signal per recipe per round. Buy now keeps the original maximum price from that signal. Waiting posts an offer at the best bid, capped by that price. Post-only means the offer waits for a seller instead of buying an existing offer. Both assume 250 milliseconds of order travel time. The waiting offer lasts up to 10 seconds from the signal and ends before the final minute of the round.");
  put(method, "p", "", "Waiting uses an estimated $0 maker trading fee. Balance rounding can still cost a fraction of a cent. Public trades and the number of buyers ahead of us help estimate whether we buy some, all or none of the contracts. We count partial fills at the amount bought. Real order priority, delays, prices and fees can differ. Lower fees alone do not mean a better net result.");
  put(method, "p", "", "The queue estimate uses displayed order depth and public trades. When displayed size shrinks, we estimate that buyers ahead have left. Once our offer is resting, a seller crossing its price can fill it. These are estimates, not guaranteed fills. Missing data is excluded. A late round result may take time to arrive, so its net result stays pending.");
  put(method, "p", "", "The test begins with the next full round after setup. It tracks two recipes independently. The totals are not spendable cash or a portfolio return. These tests leave all 37 practice accounts alone and never place live orders. Both recipes may act in one round. A missed winner means buying now made money but waiting bought nothing. An avoided loss means buying now lost money but waiting bought nothing.");
  const stamp = put(root, "p", "maker-stamp", "Updates about every 5 seconds while this panel is visible.");
  stamp.id = "maker-updated";
  let latestData = null, error = false, busy = false, timer = null, controller = null, pageActive = true;
  const visible = () => pageActive && !document.hidden && !root.hidden && !root.closest("[hidden]");
  function showStatus() {
    const age = latestData ? Date.now() - Date.parse(latestData.as_of) : NaN;
    const stale = latestData && latestData.state !== "offline" && (!Number.isFinite(age) || age > 90000 || age < -10000);
    const state = latestData?.state;
    const labels = {ready: "Comparison up to date", waiting: "Waiting for eligible signals", delayed: "Data delayed", offline: "Data unavailable"};
    status.textContent = !visible() ? "Updates paused while hidden" : error ? "Update unavailable · retrying" : stale ? "Data over 90 seconds old or time unknown" : labels[state] || "Loading comparison…";
    status.dataset.state = error || stale ? "delayed" : state || "waiting";
  }
  function render(data) {
    if (data.state === "offline" && !data.totals && latestData?.totals) {
      latestData = {...latestData, state: "offline"};
      showStatus();
      return;
    }
    latestData = data;
    const total = data.totals || {};
    const hasComparisons = numeric(total.compared) && Number(total.compared) > 0;
    const emptyLabel = data.totals ? "Waiting" : "Unknown";
    delta.textContent = hasComparisons ? signed(total.delta) : emptyLabel;
    tone(delta, hasComparisons ? total.delta : null);
    fees.textContent = !hasComparisons ? emptyLabel : numeric(total.now?.fees) && numeric(total.wait?.fees) ? signed(Number(total.now.fees) - Number(total.wait.fees)) : "Unknown";
    compared.textContent = count(total.compared);
    outcomes.textContent = counted(total.signals, "signal") + " · " + count(total.pending) + " pending · " + count(total.excluded) + " excluded/unknown · " + tradeoffsText(total);
    sample.textContent = counted(total.rounds, "distinct finished round") + " · Average net difference per finished signal: " + (hasComparisons ? signed(total.mean) : emptyLabel) + ". Small samples can be misleading. Both recipes can share a round, so comparisons are not independent evidence of future profit.";
    const reasons = total.exclusions && typeof total.exclusions === "object" && !Array.isArray(total.exclusions) ? Object.entries(total.exclusions) : [];
    exclusions.textContent = reasons.length ? "Why observations were left out: " + reasons.map(([reason, value]) => reason + " (" + count(value) + ")").join(" · ") : Number(total.excluded) > 0 ? "Some observations were left out. Reasons are not available yet." : data.totals ? "No excluded reasons reported." : "Exclusion details are unavailable.";
    const seen = new Set();
    rangesBody.replaceChildren();
    for (const row of data.rows || []) {
      if (!["settle", "lower_settle"].includes(row.key) || seen.has(row.key)) continue;
      seen.add(row.key);
      if (!rowNodes.has(row.key)) rowNodes.set(row.key, createRow(row.key));
      const ui = rowNodes.get(row.key);
      ui.card.hidden = false;
      ui.title.textContent = row.name || (row.key === "settle" ? "Hold to the result" : "Lower-price hold to the result");
      ui.caption.textContent = ui.title.textContent + ": immediate purchase and ten-second waiting results";
      ui.size.textContent = count(row.quantity) + " contracts per signal · same signal, same size";
      const rowCompared = numeric(row.compared) && Number(row.compared) > 0;
      ui.difference.textContent = rowCompared ? signed(row.delta) + " net difference" : "Waiting for results";
      tone(ui.difference, rowCompared ? row.delta : null);
      for (const [field, cells] of Object.entries(ui.cells)) {
        [row.now, row.wait].forEach((arm, index) => {
          cells[index].textContent = field === "net" || field === "fees" ? (rowCompared ? money(arm?.[field]) : "—") : count(arm?.[field]) + (field === "filled" ? " / " + count(row.compared) : "");
        });
      }
      ui.counts.textContent = counted(row.signals, "signal") + " · " + count(row.pending) + " pending · " + count(row.excluded) + " excluded/unknown";
      ui.tradeoffs.textContent = tradeoffsText(row);
      const estimates = row.sensitivity;
      const box = put(rangesBody, "div", "");
      put(box, "h3", "", ui.title.textContent);
      const pairs = estimates?.["3_visible"]?.compared;
      if (!pairs) {
        put(box, "p", "maker-muted", "Waiting for the first complete comparison under all six estimates.");
      } else {
        put(box, "p", "maker-muted", pairs + " matched signals · Earlier tests without queue estimates are excluded. Each difference is after fees versus buying now.");
        for (const seconds of [3, 10]) for (const [kind, label] of [["front","Front"],["visible","Visible"],["keep","Fixed"]]) {
          const item = estimates[seconds + "_" + kind];
          if (!item?.wait) continue;
          const line = put(box, "div", "lab-fee-line");
          put(line, "b", "", seconds + "s · " + label);
          const delta = put(line, "strong", "", signed(item.delta));
          tone(delta, item.delta);
          put(line, "span", "maker-muted", count(item.wait.filled) + " buys · " + count(item.wait.partial) +
            " partial · " + money(item.wait.fees) + " in costs · " + tradeoffsText(item));
        }
      }
      const last = row.latest;
      const states = {watching: "Watching for a fill", retrying: "Waiting to retry", settling: "Waiting for the round result", excluded: "Excluded: result unknown", settled: "Round finished"};
      ui.latest.textContent = last ? [last.ticker || "Unknown round", last.side === "yes" ? "Up (YES)" : last.side === "no" ? "Down (NO)" : "Unknown side", date(last.at), states[last.state] || "Unknown state"].join(" · ") : "No observation yet. This recipe is waiting for an eligible signal.";
      const describe = (label, arm) => label + ": " + (arm ? counted(arm.qty, "contract") + ", fees and rounding " + money(arm.fee) + ", net " + (numeric(arm.net) ? money(arm.net) : last.state === "excluded" ? "unknown" : "pending") : "not yet known");
      ui.orders.textContent = last ? describe("Buy now", last.now) + ". " + describe("Wait", last.wait) + "." : "";
      ui.reason.textContent = last?.reason ? (states[last.state] || "Latest observation") + ": " + last.reason : "";
    }
    for (const [key, ui] of rowNodes) ui.card.hidden = !seen.has(key);
    stamp.textContent = "Updated " + date(data.as_of) + " · Test started " + date(data.started) + (data.ticker ? " · " + data.ticker : "") + ". Updates about every 5 seconds while visible.";
    showStatus();
  }
  async function refresh() {
    clearTimeout(timer);
    if (!visible() || busy) { showStatus(); return; }
    busy = true;
    const currentRequest = new AbortController();
    controller = currentRequest;
    const timeout = setTimeout(() => currentRequest.abort("timeout"), 12000);
    try {
      const response = await fetch("/api/practice/maker", {credentials: "same-origin", cache: "no-store", signal: controller.signal});
      const target = new URL(response.url || location.href);
      if (response.status === 401 || (response.redirected && target.origin === location.origin && target.pathname.startsWith("/login"))) {
        location.assign("/login");
        return;
      }
      if (!response.ok) throw new Error("Unavailable");
      const data = await response.json();
      if (data.mode !== "practice" || (!Array.isArray(data.rows) && data.state !== "offline")) throw new Error("Invalid practice response");
      error = false;
      render(data);
    } catch (err) {
      if (visible() && currentRequest.signal.reason !== "hidden") error = true;
      showStatus();
    } finally {
      clearTimeout(timeout);
      controller = null;
      busy = false;
      if (visible()) timer = setTimeout(refresh, currentRequest.signal.reason === "hidden" ? 0 : 5000);
    }
  }
  function visibilityChanged() {
    clearTimeout(timer);
    if (!visible()) { controller?.abort("hidden"); showStatus(); }
    else if (!busy) refresh();
  }
  document.addEventListener("visibilitychange", visibilityChanged);
  window.addEventListener("hashchange", () => setTimeout(visibilityChanged, 0));
  new MutationObserver(visibilityChanged).observe(root, {attributes: true, attributeFilter: ["hidden"]});
  window.addEventListener("pagehide", () => { pageActive = false; clearTimeout(timer); controller?.abort("hidden"); });
  window.addEventListener("pageshow", () => { pageActive = true; visibilityChanged(); });
  refresh();
})();
