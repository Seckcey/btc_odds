/* Pure presentation of forward-test reports. No account or network access. */
const PracticeResults = (() => {
  "use strict";
  const el = id => document.getElementById("lab-" + id);
  const esc = x => String(x).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
  const displayAmount = x => x == null || !Number.isFinite(+x) ? null : Math.abs(x) < .00005 ? 0 : +x;
  const dollars = x => displayAmount(x) == null ? "—" :
    displayAmount(x).toLocaleString("en-US", {style:"currency", currency:"USD", maximumFractionDigits:Math.abs(x) > 0 && Math.abs(x) < .01 ? 4 : 2});
  const sign = x => (displayAmount(x) > 0 ? "+" : "") + dollars(x);
  const stamp = s => s ? new Date(s).toLocaleString("en-US", {month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit",timeZoneName:"short"}) : "—";
  const gain = x => '<strong class="' + (displayAmount(x) > 0 ? "lab-up" : displayAmount(x) < 0 ? "lab-down" : "") + '">' + sign(x) + '</strong>';
  const direction = s => s === "yes" ? "Up" : s === "no" ? "Down" : "No buy";
  // Sum in the paper broker's $0.0001 units so exact ties stay neutral.
  const units = amount => Math.round(Number(amount) * 10000) || 0;
  const sum = (rows, field) => rows.reduce((n, r) => n + units(r[field]), 0) / 10000;
  const metric = (label, value, note) => '<div><span>' + esc(label) + '</span><strong>' + value + '</strong><small>' + esc(note) + '</small></div>';
  const clean = r => !r.gap && !r.unknown && !["unknown","pending","held"].includes(r.state);
  const states = {skip:"No qualifying purchase", settling:"Waiting for the previous trade to settle",
    cash:"Too little cash for this size", recheck:"The signal changed during the price check",
    busy:"Another slot was placing an order", opposite:"The other direction had already been bought",
    cap:"The order with fees and rounding allowance would exceed the round limit", goal:"The target was out of reach", miss:"Order sent but nothing filled",
    pending:"Order awaiting a fill", held:"Bought, awaiting sale or settlement", closed:"Trade finished", unknown:"Missing price at order arrival"};
  function label(r) {
    if (r.group === "size") return "Size test · originally " + r.key.split("_")[1];
    if (/^exec_\d+$/.test(r.key)) return "Recheck · originally " + r.key.split("_")[1];
    if (r.key === "hundred") return "Original · smaller account test";
    if (r.key === "exec_fast") return "Immediate · timing test";
    return r.name;
  }
  function rule(r, size) {
    const exit = r.hold ? "Wait for settlement." :
      "Try to sell " + [r.goal && "at a " + r.goal + "% profit", r.loss && "at a " + r.loss + "% loss",
        r.minutes && "after " + r.minutes + " min or with 15 seconds left"].filter(Boolean).join(" or ") +
        (r.minutes ? "." : ". Otherwise wait for settlement.");
    return "During minutes " + r.minute + "–14, try to buy " + size + " at " + r.low + "–" + r.high +
      "¢ if prices are calm and the full-size signal passes. " +
      (r.entry_room ? "Require room for " + (r.entry_goal ?? 3) + "% at entry, even though this recipe waits. " : "") + exit;
  }
  function rowStatus(stat, mode, r, prior, finished) {
    if (!r.desk) return "Stress test";
    if (mode === "preview") return "Preview";
    const day = mode === "day" || mode === "cool" || (finished && stat.rounds < 672);
    const needed = day ? 96 : 672;
    if (stat.rounds < needed) return finished ? "Under 24 hours" : "Too early";
    if (mode === "cool" && prior.rounds < 96) return finished ? "Under two days" : "Too early";
    if ([stat, ...(mode === "cool" ? [prior] : [])].some(x => x.known < x.rounds * .9)) return "Data missing";
    if (stat.clean_trades < (day ? 10 : 50) || (mode === "cool" && prior.clean_trades < 10)) return "Too few trades";
    return "Comparable";
  }
  function table(b) {
    const windows = b.finished ?
      {week:b.rounds < 672 ? "Whole test · under 7 days" : "Final 7 days",
       day:b.rounds < 96 ? "Whole test · under 24 hours" : "Final 24 hours",
       preview:b.rounds < 24 ? "Whole test · preview" : "Final 6 hours · preview", cool:"Final day vs prior day"} :
      {week:"Best this week · 7 days", day:"Hot · last 24 hours", preview:"Last 6 hours · preview", cool:"Cooling off · day vs prior day"};
    for (const [key, title] of Object.entries(windows)) el("sort").querySelector('[value="'+key+'"]').textContent = title;
    const mode = el("sort").value, group = el("group").value, filter = el("filter").value;
    const period = mode === "cool" ? "day" : ["day","week","preview"].includes(mode) ? mode : "all";
    const rules = new Set();
    const rows = b.catalog.filter(r => !group || r.group === group).map(r => {
      const s = b.scores[r.key][period], prior = b.scores[r.key].prior;
      const status = rowStatus(s, mode, r, prior, b.finished);
      const f = +s.cost ? 100 * s.fees / s.cost : null;
      const change = s.rounds === 96 && prior.rounds === 96 ? s.net - prior.net : null;
      const value = {drop:s.trades ? -s.drop : null, fees:f === null ? null : -f, trades:s.trades,
        robust:s.minus_three, cool:change === null ? null : -change, name:0};
      return {r,s,f,status,change,score:Object.hasOwn(value,mode) ? value[mode] : s.trades || s.known ? s.net / b.plan.budget : null};
    }).filter(({r,status,s}) => {
      if (filter === "one") {
        const groupKey = b.groups[r.key];
        if (rules.has(groupKey)) return false;
        rules.add(groupKey);
      }
      return !filter || filter === "one" || (filter === "cash" && s.states.cash) ||
        (filter === "ready" && status === "Comparable") || (filter === "early" && status !== "Comparable");
    });
    const score = x => x.score == null ? -Infinity : +x.score;
    const tier = x => mode === "drop" && !x.s.trades ? 3 : x.status === "Comparable" ? 0 : x.r.desk ? 1 : 2;
    rows.sort((x,y) => (mode === "name" ? 0 : tier(x)-tier(y) || score(y)-score(x) || x.s.drop-y.s.drop) || label(x.r).localeCompare(label(y.r)));
    el("explain").textContent = rows.length + " shown · " + rows.filter(x => !tier(x)).length + " comparable. " +
      (windows[period] || "Whole test") + " through " + stamp(b.through) +
      ". Same starting cash and order size. Open a name for the reason behind each trade. Early results are descriptive.";
    const heads = ["Recipe", "After fees", "Trades", "Biggest drop", "Without best 3", "1¢ worse", "Fees / $100 spent",
      ...(mode === "cool" ? ["Change vs prior day"] : []), "Evidence"];
    const names = new Map(b.catalog.map(r => [r.key, label(r)]));
    el("table").innerHTML = rows.length ? "<table><thead><tr>" + heads.map(h => '<th scope="col">'+h+'</th>').join("") +
      "</tr></thead><tbody>" + rows.map(({r,s,f,status,change}) => {
        const twin = b.groups[r.key] !== r.key ? '<small>Same rules as ' + esc(names.get(b.groups[r.key])) + '</small>' : "";
        const extra = (s.states.cash || 0) + " cash skips · " + s.pending + " open";
        return '<tr><th scope="row"><button type="button" data-key="'+esc(r.key)+'">'+esc(label(r))+'</button>'+twin+'</th>' +
          [s.trades || s.known ? gain(s.net) : "—", s.trades + "<small>" + s.wins + " wins</small>", s.trades ? dollars(s.drop) : "—",
           gain(s.minus_three), s.trades ? gain(s.penny) : "—", dollars(f), ...(mode === "cool" ? [gain(change)] : []),
           status + "<small>" + s.known + "/" + s.rounds + " known · " + extra + "</small>"]
            .map((x,i) => '<td data-label="'+heads[i+1]+'">'+x+'</td>').join("") + "</tr>";
      }).join("") + "</tbody></table>" : '<p>No recipes match. Try “Show everyone” or another period.</p>';
  }
  function summary(b, current) {
    const p = b.plan, c = b.challenge, slots = p.slots.map((_,i) => b.scores["slot"+(i+1)].all);
    const result = sum(slots,"net"), early = Date.parse(b.actual_end) < Date.parse(p.end);
    const progress = b.interrupted ? "Rules changed · interrupted" : b.finished ? b.actual_end === p.start ? "Cancelled before start" : early ? "Ended early" : "Test finished" : "Test in progress";
    const enough = b.finished && !b.interrupted && !early && c.known >= b.rounds * .9 && c.known && p.days >= 7 &&
      (c.both || 0) + (c.left || 0) >= 50 && (c.both || 0) + (c.right || 0) >= 50;
    const verdict = b.interrupted ? "Interrupted · no verdict" :
      b.actual_end === p.start ? "Cancelled · no verdict" :
      p.days === 1 ? "One-day test · rankings only, no verdict" :
      early ? (b.finished ? "Ended early · no verdict" : "Ending early · no verdict") :
      b.groups[p.baseline] === b.groups[p.challenger] ? "Same normalized rules" :
      !enough ? (b.finished ? "Insufficient evidence" : "Too early or incomplete") : +c.delta > 0 ? "Challenger ahead" : +c.delta < 0 ? "Current recipe ahead" : "Tied";
    el("summary").innerHTML = metric("Each solo copy", dollars(p.budget), p.size + " contracts per buy") +
      metric("Shared result", b.rounds ? gain(result) : "—", slots.length+" slots · finished trades only") +
      metric("Challenger minus current", c.known ? gain(c.delta) : "—", verdict) +
      metric(progress, String(b.rounds), (c.known || 0)+" shared clean rounds");
    const name = k => label(b.catalog.find(r => r.key === k));
    el("dates").textContent = stamp(p.start) + " – " + stamp(b.interrupted ? b.through : b.actual_end) + " · " + name(p.challenger) + " vs " + name(p.baseline) +
      ". Test result uses new, mutually known rounds. A verdict requires the full planned duration of at least 7 days, 50 trades each and 90% known.";
    const unused = (Math.round(p.budget*100) - p.slots.reduce((n,s) => n + Math.round(s.cash*100), 0)) / 100;
    const available = current ? unused + sum(p.slots.map((_,i) => current["slot"+(i+1)]),"cash") : null;
    el("wallet").innerHTML = "<p>" + dollars(p.budget) + " starting wallet · " + dollars(unused) + " unassigned · " +
      (p.cap ? dollars(p.cap) + " per round" : "No added round limit") +
      (current ? " · " + dollars(available) + " cash including unassigned money" : "") + "</p>" +
      p.slots.map((s,i) => {
        const k = "slot"+(i+1), t = b.scores[k].all, m = current?.[k], reason = m?.event?.state;
        return '<div class="lab-line"><div><b>Slot ' + (i+1) + " · " + esc(name(s.key)) + "</b><small>" + dollars(s.cash) +
          " initial · " + s.size + " per buy · " + t.trades + " finished · " + (t.states.cap||0) + " limit skips · " +
          (t.states.opposite||0) + " conflicts · " + (t.states.cash||0) + " cash skips</small>" +
          (+t.locked > 0 ? "<small>" + dollars(t.locked) + " still tied up in unknown results. No proceeds credited.</small>" : "") +
          (m ? "<small>" + dollars(m.cash) + " available · " + dollars(m.reserve) + " pending · " + m.open + " open · " +
            esc(reason && reason !== "skip" ? states[reason] : "Watching") + "</small>" : "") +
          "<small>Solo test at " + p.size + " per buy earned " + sign(b.scores[s.key].all.net) + " with the full budget.</small></div>" +
          gain(t.net) + "</div>";
      }).join("") + b.pairs.map(x => "<p><b>Slots " + x.a.slice(-1) + " and " + x.b.slice(-1) + "</b> · " +
        (x.known||0) + " known rounds · " + (x.same||0) + " same side out of " + (x.both||0) +
        " shared buys · " + (x.both_lost||0) + " losses together · worst joint loss " + dollars(x.worst) + ".</p>").join("");
  }
  return {el,esc,dollars,sign,units,stamp,gain,direction,clean,states,label,rule,table,summary};
})();
