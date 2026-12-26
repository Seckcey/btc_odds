"use strict";
const cash = x => x.toLocaleString("en-US", {style:"currency",currency:"USD"});
function update(form, selected=false) {
  const option = form.elements.recipe.selectedOptions[0];
  if (!option || !option.value) return;
  const quantity = form.elements.quantity;
  const share = Number(option.dataset.share);
  // A limit set for one recipe that spends a share stays when changing to another.
  if (selected && !(share && form.dataset.share)) quantity.value = option.dataset.size;
  form.dataset.share = share || "";
  const size = quantity.valueAsNumber;
  form.querySelector(".size-label").textContent = share ? "Most contracts per buy" : "Contracts per buy";
  form.querySelector(".result").textContent = option.dataset.real;
  form.querySelector(".practice").textContent = option.dataset.score;
  form.querySelector(".rule").textContent = option.dataset.rule;
  const note = form.querySelector(".estimate");
  if (share) {
    // These recipes spend a share of the slot's cash, so the number of contracts depends on the price.
    const budget = Math.max(0, form.elements.budget.valueAsNumber || 0);
    const spend = budget * share / 100, least = budget * Number(option.dataset.least) / 100;
    note.classList.toggle("negative", least < 1);
    note.textContent = !quantity.validity.valid ? "Choose 1 to 100 contracts." :
      "Spends up to " + cash(spend) + " with fees on the first purchase" +
      (spend < 1 ? ". That may be too little for one contract." :
       ", and never more than " + size + (size === 1 ? " contract" : " contracts") + "." +
       (least < 1 ? " Its smallest purchases may be too little for one contract. Then it skips them." : "") +
       " Later purchases follow the cash that is left.");
    return;
  }
  const band = option.dataset.band.split(",").map(Number);
  const estimate = band.map(p => (p + .07*p*(1-p))*size);
  const low = form.elements.budget.valueAsNumber < estimate[0];
  note.classList.toggle("negative", low);
  note.textContent = quantity.validity.valid ?
    "Estimated purchase with fees " + estimate.map(cash).join("–") +
    (low ? ". Too little cash at this size." : ". Actual fills may vary.") +
    (size !== Number(option.dataset.size) ? " Size differs from practice." : "") :
    "Choose 1 to 100 contracts.";
}
function wire(area) {
  const form = area.querySelector(".setup");
  if (form) {
    update(form);
    form.addEventListener("input", event => update(form, event.target.name === "recipe"));
  }
  area.querySelectorAll("form").forEach(f => f.addEventListener("input", () => area.dataset.dirty = "true"));
}
document.querySelectorAll(".slot").forEach(wire);
const sync = document.getElementById("sync");
const tile = document.getElementById("round-tile");
const localTime = new Intl.DateTimeFormat("en-US", {
  timeZone:tile.dataset.zone, hour:"numeric", minute:"2-digit", second:"2-digit", timeZoneName:"short"
});
const comparisons = {
  greater_or_equal: {yes:"at or above", no:"below"},
  greater: {yes:"above", no:"at or below"},
};
let currentRound = null;
function updateRules() {
  if (!currentRound) return;
  const {market, now, offline} = currentRound;
  for (const rule of document.querySelectorAll(".pick-rule")) {
    const side = rule.closest(".pick").dataset.side;
    const close = Date.parse(rule.dataset.close);
    let text;
    if (now >= close) {
      text = "This round ended. Waiting for Kalshi to confirm the result.";
    } else if (offline || !market) {
      text = "Waiting for the round to update. Check Kalshi for the latest price.";
    } else if (market.ticker !== rule.dataset.ticker || market.close !== close) {
      text = "This trade belongs to a different round. Its target is not shown here.";
    } else {
      const comparison = comparisons[market.strike_type]?.[side];
      text = comparison && Number.isFinite(market.target) && market.target > 0
        ? "To win at the end, Bitcoin’s final 60-second average must be " + comparison + " " + cash(market.target) + "."
        : "Waiting for Kalshi’s price to beat and the rule for a tie.";
    }
    if (rule.textContent !== text) rule.textContent = text;
  }
}
tile.addEventListener("round-display", event => {
  currentRound = event.detail;
  updateRules();
});
function syncStatus(connected) {
  const stamp = localTime.format(new Date());
  const label = document.getElementById("picks-sync");
  const fresh = connected && document.getElementById("round-picks").dataset.worker === "ok";
  label.textContent = fresh ? "Positions updated " + stamp : "Positions may be out of date · Check Kalshi";
  document.body.classList.toggle("picks-stale", !fresh);
  if (sync) {
    sync.textContent = connected ? "Desk updated " + stamp : "Desk connection lost · Check Kalshi";
    sync.classList.toggle("negative", !connected);
  }
}
let pending = false;
let visibilityVersion = 0;
async function refresh() {
  if (pending || document.hidden) return;
  pending = true;
  const version = visibilityVersion;
  try {
    const response = await fetch(sync ? "/?update=1" : "/round?update=1",
      {cache:"no-store",signal:AbortSignal.timeout(6000)});
    if (response.redirected) return location.assign("/signin");
    if (!response.ok) throw new Error();
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    if (version !== visibilityVersion || document.hidden) return;
    for (const old of document.querySelectorAll("[data-refresh]")) {
      const next = doc.getElementById(old.id);
      if (!next) throw new Error();
      if (old.classList.contains("slot")) {
        if (next.dataset.rev === old.dataset.rev &&
            (old.dataset.dirty || old.contains(document.activeElement) || old.matches(":hover"))) {
          old.querySelector(".state").textContent = next.querySelector(".state").textContent;
          continue;
        }
        wire(next);
      }
      if (old.id === "activity" && old.matches(":hover")) continue;
      old.replaceWith(next);
    }
    const current = document.getElementById("limit-rev");
    if (current && !current.closest("details").open) {
      current.value = doc.getElementById("limit-rev").value;
      current.form.elements.cap.value = doc.getElementById("limit-rev").form.elements.cap.value;
    }
    updateRules();
    syncStatus(true);
  } catch {
    syncStatus(false);
  } finally {
    pending = false;
    if (version !== visibilityVersion && !document.hidden) refresh();
  }
}
setInterval(refresh, 5000);
document.addEventListener("visibilitychange", () => {
  visibilityVersion++;
  if (document.hidden) document.body.classList.add("picks-stale");
  else refresh();
});
refresh();
