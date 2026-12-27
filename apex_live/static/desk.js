"use strict";
const cash = x => x.toLocaleString("en-US", {style:"currency",currency:"USD"});
function update(form, selected=false) {
  const option = form.elements.recipe.selectedOptions[0];
  // Only a slot without cash has this line. The amount is empty while the desk can't say how much is left.
  const give = form.querySelector(".give"), left = document.getElementById("left")?.dataset.left;
  if (give) give.textContent = "Left to give: " + (left ? cash(Math.max(0, Number(left))) : "not known right now");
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
  const budget = form.elements.budget;
  // A resumed slot keeps its exact cash. The field shows it in whole cents, rounded down.
  const money = budget.disabled ? Number(budget.dataset.cash) : budget.valueAsNumber || 0;
  const say = (text, level="") => {
    if (note.textContent !== text) note.textContent = text;
    note.classList.toggle("negative", level === "bad");
    note.classList.toggle("careful", level === "careful");
  };
  // Clear the last answer first. Otherwise a size that is too large for the cash stays wrong after a correction.
  quantity.setCustomValidity("");
  budget.setCustomValidity("");
  if (!quantity.validity.valid) return say("Choose 1 to 100 contracts.", "bad");
  if (give && left && Math.round(money * 100) > Math.round(Number(left) * 100)) {
    const why = Number(left) > 0 ? "Only " + cash(Number(left)) + " is left to give. Choose a smaller budget, or free up another slot’s cash." :
      "Nothing is left to give. Free up another slot’s cash, or add money at Kalshi.";
    budget.setCustomValidity(why);
    return say(why, "bad");
  }
  const contracts = n => n + (n === 1 ? " contract" : " contracts");
  if (share) {
    // These recipes spend a share of the slot's cash, so the number of contracts depends on the price.
    const spend = money * share / 100, least = money * Number(option.dataset.least) / 100;
    const need = Number(option.dataset.need || 0);
    if (money && money < need) {
      const why = "Not enough cash for one contract. This recipe spends at most " + share +
        "% of it at a time, so the slot needs at least " + cash(Math.ceil(need * 100 - 1e-6) / 100) + ".";
      quantity.setCustomValidity(why);
      return say(why, "bad");
    }
    return say("Spends up to " + cash(spend) + " with fees on the first purchase" +
      (spend < 1 ? ". That may be too little for one contract." :
       ", and never more than " + contracts(size) + "." +
       (least < 1 ? " Its smallest purchases may be too little for one contract. Then it skips them." : "") +
       " Later purchases follow the cash that is left."), money && least < 1 ? "careful" : "");
  }
  // The same limit as the desk's own check before each purchase: price and fee, rounded up as Kalshi does, plus a
  // cent and a hundredth of a cent per contract. In hundredths of a cent, so that both agree to the last digit.
  const [low, high] = option.dataset.band.split(",").map(Number);
  const cost = (p, n) => Math.ceil((p + .07*p*(1-p)) * n * 1e4 - 1e-6) + 100 + n;
  const have = Math.floor(money * 1e4 + 1e-6);
  const up = x => cash(Math.ceil(x / 100) / 100);
  const least = cost(low, size), most = cost(high, size);
  const range = "One buy costs " + up(least) + " to " + up(most) + " with fees.";
  if (!money) return say(range);
  let fits = size;
  while (fits && cost(high, fits) > have) fits--;
  const advice = fits ? " Use " + fits + " or fewer to cover the highest price." : " Give it more cash.";
  if (have < least) {
    quantity.setCustomValidity("Not enough cash. " + contracts(size) + " cost " + up(least) + " or more.");
    return say("Not enough cash. " + range + (fits ? " Use " + fits + " or fewer." : " Give it more cash."), "bad");
  }
  if (fits < size) return say(range + " It can buy only when the price is low." + advice, "careful");
  const lost = " A lost trade can cost all of that.";
  if (have - most < least) return say(range + lost + " After one, this slot may not have enough for this size.", "careful");
  say(range + lost + (size !== Number(option.dataset.size) ? " Practice used " + contracts(Number(option.dataset.size)) + "." : ""));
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
  const needs = document.getElementById("needs");
  if (needs && !connected) {
    needs.className = "warn";
    needs.textContent = "This page can’t reach the desk. What you see may be old. Check Kalshi.";
  }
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
      // Leaving equal parts alone keeps the keyboard's place, and screen readers don't repeat them.
      if (old.isEqualNode(next)) continue;
      if (old.id === "needs") {
        old.className = next.className;
        old.replaceChildren(...next.childNodes);
        continue;
      }
      if (old.classList.contains("slot")) {
        if (next.dataset.rev === old.dataset.rev &&
            (old.dataset.dirty || old.contains(document.activeElement) || old.matches(":hover"))) {
          old.querySelector(".state").replaceWith(next.querySelector(".state"));
          continue;
        }
        wire(next);
      }
      if (old.id === "activity" && old.matches(":hover")) continue;
      old.replaceWith(next);
    }
    // A card that stayed as it was still needs the new amount that is left.
    document.querySelectorAll(".setup").forEach(form => update(form));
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
