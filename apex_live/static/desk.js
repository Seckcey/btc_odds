"use strict";
const cash = x => x.toLocaleString("en-US", {style:"currency",currency:"USD"});
function update(form, selected=false) {
  const option = form.elements.recipe.selectedOptions[0];
  if (!option) return;
  const quantity = form.elements.quantity;
  if (selected) quantity.value = option.dataset.size;
  const size = quantity.valueAsNumber;
  const band = option.dataset.band.split(",").map(Number);
  const estimate = band.map(p => (p + .07*p*(1-p))*size);
  form.querySelector(".result").textContent = option.dataset.real;
  form.querySelector(".practice").textContent = option.dataset.score;
  form.querySelector(".rule").textContent = option.dataset.rule;
  const note = form.querySelector(".estimate");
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
let pending = false;
async function refresh() {
  if (pending || document.hidden) return;
  pending = true;
  try {
    const response = await fetch("/?update=1", {cache:"no-store",signal:AbortSignal.timeout(6000)});
    if (response.redirected) return location.assign("/signin");
    if (!response.ok) throw new Error();
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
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
    if (!current.closest("details").open) {
      current.value = doc.getElementById("limit-rev").value;
      current.form.elements.cap.value = doc.getElementById("limit-rev").form.elements.cap.value;
    }
    sync.textContent = "Desk updated " + new Date().toLocaleTimeString();
    sync.classList.remove("negative");
  } catch {
    sync.textContent = "Desk connection lost · Check Kalshi";
    sync.classList.add("negative");
  } finally { pending = false; }
}
setInterval(refresh, 5000);
document.addEventListener("visibilitychange", refresh);
refresh();
