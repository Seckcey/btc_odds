/* This panel keeps real figures in form controls only. */
const PracticeCompare = (() => {
  "use strict";
  const {el,esc,dollars,sign,units,stamp,gain,direction,clean,states,label,rule} = PracticeResults;
  const reason = x => ({market_settlement:"The round settled", time_deadline:"The time limit arrived",
    loss_stop:"The loss trigger fired", unobserved_entry:"The order price went missing"}[x] ||
    (x?.startsWith("target_") ? "The profit target was reached" : "The position closed"));
  function choices(node, rows, keep) {
    const saved = keep ? node.value : "";
    const entries = Object.entries(rows).sort((a,b) => Date.parse(b[1].end) - Date.parse(a[1].end));
    node.replaceChildren(...entries.map(([t,x]) => new Option(stamp(x.end)+" · "+t,t)));
    if (rows[saved]) node.value = saved;
    node.disabled = !entries.length;
  }
  function describe(e) {
    if (!e) return "No recorded round yet. Missing prices stay unknown.";
    const chunks = [];
    if (!e.at && e.signal) chunks.push("Saw " + direction(e.signal.side) + " at up to " +
      (+e.signal.limit*100).toFixed(2) + "¢ on " + stamp(e.signal.at) + ".");
    if (e.at) chunks.push("Tried " + direction(e.side) + " at up to " + (+e.limit*100).toFixed(2) + "¢ on " + stamp(e.at) + ".");
    if (e.filled) chunks.push("Bought " + Number(e.qty) + " at an average of " + (+e.price*100).toFixed(3) +
      "¢ on " + stamp(e.filled) + ". Paid " + dollars(e.cost) + " including purchase fees.");
    chunks.push(e.reason === "missing_episode" ? "Trade record unavailable. Result unknown." : e.reason === "unconfirmed_result" ? "Still unsettled after 24 hours. Result unknown." : (states[e.state] || "Awaiting details") + ".");
    if (e.net != null) chunks.push(reason(e.reason) + " on " + stamp(e.closed) + ". Received " + dollars(e.received) +
      ". Total fees " + dollars(e.fee) + ". Result after fees " + sign(e.net) + ".");
    if (e.gap || e.unknown) chunks.push("Some prices were unavailable. This round stays out of matched comparisons.");
    return chunks.join(" ");
  }
  function pair(a,left,right) {
    const entries = Object.entries(left).filter(([t,x]) => clean(x) && right[t] && clean(right[t]));
    const counts = [0,0,0,0];
    let together = 0, lost = 0, net = 0, worst = 0;
    for (const [t,x] of entries) {
      const y = right[t], mask = Number(x.state === "closed") + 2 * Number(y.state === "closed");
      counts[mask]++;
      net += units(y.net) - units(x.net);
      if (mask === 3) {
        together += Number(x.side === y.side);
        lost += Number(x.net < 0 && y.net < 0);
        worst = Math.min(worst, units(x.net)+units(y.net));
      }
    }
    const key = el("left").value, other = el("right").value;
    const x = a.scores[key].all, y = a.scores[other].all;
    const names = [key,other].map(k => a.catalog.find(r => r.key === k));
    const differences = Object.entries({minute:"start minute",goal:"profit target",loss:"loss trigger",minutes:"exit time",hold:"holding to settlement",low:"minimum entry price",high:"maximum entry price",entry_goal:"room for profit at entry"}).filter(([k])=>names[0][k] !== names[1][k]).map(([,text])=>text);
    const heading = a.groups[key] === a.groups[other] ? "Both use the same rules in this test." :
      "Different rules include " + (differences.join(", ") || "the full-size entry screen or simulated fills") + ".";
    const notes = [x,y].map((r,i) => "<p><b>"+esc(label(names[i]))+"</b> · "+esc(rule(names[i],a.plan.size))+
      " Cash skips "+(r.states.cash||0)+" · missed orders "+(r.states.miss||0)+" · held or pending "+r.pending+".</p>");
    el("pair-text").innerHTML = "<p>"+heading+"</p>" + notes.join("") +
      "<p>Second minus first " + (entries.length ? gain(net / 10000) : "—") + " on " + entries.length + " shared clean rounds. " +
      Math.max(0,a.rounds-entries.length) + " missing or pending. A clear decision to sit out counts as $0.</p>" +
      "<p>Both bought " + counts[3] + " times · first only " + counts[1] + " · second only " + counts[2] +
      " · neither " + counts[0] + ".</p><p>Same direction " + together + " of " + counts[3] +
      " · both lost " + lost + " times · worst combined loss " + dollars(worst / 10000) +
      ". Frequent agreement means both can lose together.</p>";
  }
  function fixedDifference(value, digits) {
    const text = value.toFixed(digits);
    return Number(text) === 0 ? (0).toFixed(digits) : text;
  }
  function actual(e) {
    if (!e || !clean(e)) return "No reliable match. Pick a completed, well-recorded practice round.";
    const live = el("side").value, bought = live !== "skip", practice = e.state === "closed";
    const result = bought ? Number(el("net").value) : 0;
    const fee = bought ? Number(el("fees").value) : 0;
    const lines = [describe(e), "Real result " + sign(result) + ". Real minus practice " +
      sign(result - Number(e.net || 0)) + ". Fee difference " + sign(fee - Number(e.fee || 0)) + "."];
    if (bought !== practice) lines.push(bought ? "Only the real desk bought." : "Only practice bought.");
    else if (bought) lines.push((live === e.side ? "Both picked " + direction(live) : "Different sides") +
      ". Real minus practice, " + fixedDifference(Number(el("qty").value)-Number(e.qty), 2) + " contracts and " +
      fixedDifference(Number(el("price").value)-Number(e.price)*100, 3) + "¢ per contract.");
    if (bought && el("time").value) {
      const when = new Date(el("time").value).getTime(), end = Date.parse(e.end);
      if (!Number.isFinite(when) || when >= end || when < end-900000) return "That order time falls outside the selected round.";
      if (e.at) lines.push("Real order time minus practice " + fixedDifference((when - Date.parse(e.at))/1000, 2) + " seconds.");
    }
    return lines.join(" ");
  }
  function attach(getBoard, history) {
    let generation = 0, rounds = {}, matches = {};
    function story() {
      const b = getBoard(), key = el("detail").value;
      if (!b || !key) return;
      const slot = key.startsWith("slot") ? b.plan.slots[+key.slice(-1)-1] : null;
      const r = b.catalog.find(x => x.key === (slot?.key || key));
      const e = rounds[el("ticker").value];
      el("story").textContent = rule(r,slot?.size || b.plan.size) + " " + describe(e);
    }
    function clear() {
      for (const id of ["qty","price","fees","net","time"]) el(id).value = "";
      el("verified").checked = false;
      el("side").value = "skip";
      liveFields();
    }
    window.addEventListener("pagehide", clear);
    window.addEventListener("pageshow", event => { if (event.persisted) clear(); });
    function liveFields() {
      const show = el("side").value !== "skip";
      el("live-fields").hidden = !show;
      for (const id of ["qty","price","fees","net","time"]) {
        el(id).disabled = !show;
        el(id).required = show && id !== "time";
      }
      el("diff").textContent = "";
    }
    async function refresh(keep=false) {
      refresh.retry = false;
      const b = getBoard(), v = ++generation;
      if (!b) return;
      const [a,z,d,m] = ["left","right","detail","match"].map(id => el(id).value);
      const old = el("round").value;
      if (!keep) clear();
      matches = {}; rounds = {};
      el("actual").querySelector('[type="submit"]').disabled = true;
      if (!keep) el("round").replaceChildren();
      try {
        const [x,y,detail,match] = await Promise.all([a,z,d,m].map(history));
        if (generation !== v || getBoard() !== b) return;
        pair(b,x,y);
        choices(el("ticker"),detail,keep);
        rounds = detail;
        story();
        matches = Object.fromEntries(Object.entries(match).filter(([,e]) => clean(e)));
        choices(el("round"),matches,keep);
        const slot = b.plan.slots[+m.slice(-1)-1], recipe = b.catalog.find(r => r.key === slot.key);
        if (el("round").value !== old) clear();
        el("version").textContent = label(recipe)+" · "+slot.size+" per order · recipe version "+recipe.version +
          (el("round").value ? ". Only completed, well-recorded rounds appear." : ". No reliable matching rounds yet.");
        el("actual").querySelector('[type="submit"]').disabled = !el("round").value;
      } catch {
        if (generation !== v) return;
        for (const id of ["story","version","pair-text"]) el(id).textContent = "Round details unavailable. Try again in a moment.";
        refresh.retry = true;
        if (!keep) {
          choices(el("ticker"),{},false); choices(el("round"),{},false); clear();
        } else {
          el("ticker").disabled = true;
          el("round").disabled = true;
        }
      }
    }
    for (const id of ["left","right","detail","match"]) el(id).addEventListener("change", () => refresh(id !== "match"));
    el("ticker").addEventListener("change", story);
    el("round").addEventListener("change", clear);
    el("side").addEventListener("change", liveFields);
    el("clear").addEventListener("click", clear);
    el("actual").addEventListener("input", () => { el("diff").textContent = ""; });
    el("actual").addEventListener("submit", e => {
      e.preventDefault();
      el("diff").textContent = actual(matches[el("round").value]);
    });
    liveFields();
    return refresh;
  }
  return {attach};
})();
