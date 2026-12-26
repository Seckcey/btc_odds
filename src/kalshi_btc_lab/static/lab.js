(() => {
  "use strict";
  const {el, stamp, label, dollars, table, summary} = PracticeResults;
  const route = "/api/practice/lab";
  let status, board, waiting, busy = false, saving = false, initialized = false;
  const cache = new Map();
  async function load(path, init = {}) {
    const r = await fetch(route + path, {credentials:"same-origin", cache:"no-store",
      signal:AbortSignal.timeout?.(10000), ...init});
    if (r.status === 401) location.assign("/login");
    const data = await r.json();
    if (!r.ok) throw Object.assign(new Error(data.error || "Results unavailable."), {status:r.status});
    if (path === "/status") data.serverTime = Date.parse(r.headers.get("Date")) || Date.now();
    return data;
  }
  const refreshDetails = PracticeCompare.attach(() => board, key => {
    if (!cache.has(key)) cache.set(key, load("/"+board.plan.id+"/"+key).catch(error => { cache.delete(key); throw error; }));
    return cache.get(key);
  });
  function select(node, items, value) {
    node.replaceChildren(...items.map(([k,n]) => new Option(n,k)));
    if (items.some(([k]) => k === value)) node.value = value;
  }
  function setPlan(show) {
    el("plan").hidden = !show;
    el("new").setAttribute("aria-expanded",String(show));
    if (show) el("budget").focus();
  }
  function splits(even=false) {
    const n = +el("number").value, cents = Math.round(+el("budget").value*100);
    let used = 0;
    for (let i=1; i<=4; i++) {
      const group = el("group"+i);
      group.hidden = group.disabled = i > n;
      if (group.disabled) continue;
      if (even && cents > 0) el("cash"+i).value = ((Math.floor(cents/n) + Number(i <= cents%n))/100).toFixed(2);
      used += Math.round(+el("cash"+i).value * 100);
    }
    el("balance").textContent = used > cents ? "Over the shared budget by "+dollars((used-cents)/100)+". Lower an allocation." :
      dollars(used/100) + " assigned · " + dollars((cents-used)/100) + " left unused.";
    el("submit").disabled = saving || used > cents;
  }
  function setup(items) {
    const options = items.map(r => [r.key,label(r)]);
    const defaults = ["settle","no_stop","later_hold","hold"];
    select(el("base"),options,defaults[0]);
    const candidates = () => select(el("challenger"),options.filter(([key]) => key !== el("base").value),
      el("challenger").value || defaults[1]);
    candidates();
    el("base").onchange = candidates;
    for (let i=1; i<=4; i++) {
      const slot = document.createElement("fieldset");
      slot.id = "lab-group"+i;
      slot.className = "lab-fields";
      slot.innerHTML = '<legend>Slot '+i+'</legend><label>Recipe<select id="lab-slot'+i+'"></select></label>'+
        '<label>Share ($)<input id="lab-cash'+i+'" type="number" step=".01" min=".01" max="9999999.99" required></label>'+
        '<label>Contracts per buy<input id="lab-count'+i+'" type="number" min="1" max="100" value="5" required></label>';
      el("slots").append(slot);
      select(el("slot"+i),options,defaults[i-1]);
    }
    splits(); initialized = true;
  }
  function form() {
    const slots = Array.from({length:+el("number").value},(_,i) => ({
      key:el("slot"+(i+1)).value,cash:Number(el("cash"+(i+1)).value).toFixed(2),size:+el("count"+(i+1)).value
    }));
    return {budget:Number(el("budget").value).toFixed(2),size:+el("size").value,
      cap:el("cap").value ? Number(el("cap").value).toFixed(2) : null,days:+el("days").value,
      baseline:el("base").value,challenger:el("challenger").value,slots};
  }
  async function submit(data, start) {
    if (saving) return;
    saving = true;
    el("end").disabled = true;
    splits();
    const msg = el(data.finish ? "message" : "plan-error");
    msg.textContent = "";
    try {
      const plan = await load("",{method:"POST",headers:{"Content-Type":"application/json",
        "X-Practice-CSRF":el("plan").dataset.token || "local"},body:JSON.stringify(data)});
      setPlan(false);
      el("confirm").hidden = true;
      waiting = data.finish ? null : plan.id;
      if (data.finish) el("message").dataset.finishing="yes";
      el("new").disabled = true;
      el("message").textContent = data.finish ?
        (plan.end === start ? "Scheduled test cancelled." : "Ending after this round. Waiting for open trades to settle.") :
        "Practice test saved. First round starts "+stamp(plan.start)+".";
      await refresh();
    } catch (err) {
      msg.textContent = err.message + (err.status === 400 ? "" : " Check Saved tests before retrying.");
    } finally { saving = false; el("end").disabled=false; splits(); }
  }
  function showBoard(next, active) {
    const same = next.plan.id === board?.plan.id;
    // An older test can hold recipes that no longer exist.
    const now = new Set(status.catalog.map(r => r.key));
    board = {...next, catalog:next.catalog.filter(r => now.has(r.key))};
    cache.clear();
    el("run").hidden = false;
    if (!same) {
      const list = board.catalog.map(r => [r.key,label(r)]);
      const slots = board.plan.slots.map((s,i)=>["slot"+(i+1),"Slot "+(i+1)+" · "+label(board.catalog.find(r=>r.key===s.key))]);
      select(el("detail"),[...list,...slots],board.plan.baseline);
      select(el("match"),slots);
      select(el("left"),list,board.plan.baseline);
      select(el("right"),list,board.plan.challenger);
      el("confirm").hidden = true;
    }
    table(board);
    summary(board,active);
    refreshDetails(same);
  }
  let repeat = false;
  async function refresh() {
    if (location.hash !== "#lab" || document.hidden) return;
    if (busy) { repeat = true; return; }
    busy = true;
    try {
      status = await load("/status");
      if (status.finished && !waiting && el("message").dataset.finishing) {
        el("message").textContent = "";
        delete el("message").dataset.finishing;
      }
      const age = status.serverTime - Date.parse(status.at);
      const fresh = age >= -5000 && age < 45000;
      if (!initialized) setup(status.catalog);
      const previous = el("archive").value;
      if (waiting && status.id === waiting) {
        el("message").textContent = "";
        el("archive").value = "";
        waiting = null;
      }
      if (status.runs.map(r=>r.id).join() !== Array.from(el("archive").options,x=>x.value).join() || !el("archive").value) {
        select(el("archive"),status.runs.map(r=>[r.id,stamp(r.start)+" · "+dollars(r.budget)+" · "+r.days+(r.days === 1 ? " day" : " days")]),
          el("archive").value || status.id || previous);
      }
      el("new").disabled = !fresh || !status.finished || !!waiting;
      if (el("new").disabled && !saving) setPlan(false);
      el("empty").hidden = !!status.runs.length;
      const id = el("archive").value, live = id === status.id && !status.finished;
      const selectedRun = status.runs.find(r => r.id === id);
      const canFinish = live && selectedRun && fresh && !status.stopping && status.can_finish;
      if (!canFinish || board?.plan.id !== id) el("finish").hidden = true;
      const scheduled = live && status.serverTime < Date.parse(selectedRun?.start);
      const action = scheduled ? "Cancel scheduled test" : "Finish after this round";
      if (el("finish").hidden || el("finish").textContent !== action) el("confirm").hidden = true;
      el("finish").textContent = action;
      el("end-note").textContent = scheduled ? "Cancel before the first round? The saved test will have no trades." :
        selectedRun?.days === 1 ? "Ending early leaves less than 24 hours for rankings. History stays saved and open trades still settle." :
        "Tests ended early receive no challenge verdict. History stays saved and open trades still settle.";
      el("end").textContent = scheduled ? "Cancel scheduled test" : "End this practice test";
      el("continue").textContent = scheduled ? "Keep scheduled test" : "Keep testing";
      const priceAge = status.serverTime-Date.parse(status.quote);
      el("status").textContent = !fresh ? "Lab delayed. Last report "+stamp(status.at)+". Results may be old." :
        waiting ? "Practice test saved. Waiting for the lab to schedule it." :
        !status.id ? "Ready for your first test." : status.finished ? "Test saved. You can start a new one." :
        status.stopping ? (scheduled ? "Cancelling scheduled test." : "Finishing early. Open positions still settle.") :
        !live ? "Viewing an older test. Your latest test is still running." :
        status.serverTime < Date.parse(selectedRun?.start) ? "Starts "+stamp(selectedRun.start)+"." :
        status.serverTime >= Date.parse(selectedRun?.end) ? "Waiting for remaining trades to settle." :
        status.quote && priceAge >= -1000 && priceAge < 6000 ? "Receiving practice prices · "+stamp(status.quote) :
        "Waiting for fresh prices or settlement. Last check "+stamp(status.at)+".";
      if (!id || !selectedRun) { el("run").hidden=true; return; }
      const current = fresh && live ? status.current : null;
      if (board?.plan.id !== id || (id === status.id && (status.updated !== board.updated || status.finished !== board.finished))) {
        const next = await load("/"+id+"/scores");
        if (el("archive").value === id) showBoard(next,current);
      } else {
        el("run").hidden = false;
        summary(board,current);
        if (refreshDetails.retry) refreshDetails(true);
      }
      el("finish").hidden = !canFinish || el("archive").value !== id || board?.plan.id !== id || board.finished;
    } catch {
      el("new").disabled = true;
      el("finish").hidden = el("confirm").hidden = true;
      el("status").textContent = "Lab report unavailable. Any numbers shown are older. Retrying in 5 seconds.";
    } finally {
      busy = false;
      if (repeat) {repeat = false; refresh();}
    }
  }
  el("new").onclick = () => setPlan(el("plan").hidden);
  el("cancel").onclick = () => setPlan(false);
  el("plan").oninput = () => splits();
  el("number").onchange = () => splits();
  el("split").onclick = () => splits(true);
  el("plan").onsubmit = e => {e.preventDefault();submit(form());};
  el("finish").onclick = () => { el("confirm").hidden=false; };
  el("end").onclick = () => {
    const id = el("archive").value;
    const run = status?.runs.find(r => r.id === id);
    if (run && !el("finish").hidden && id === status.id && id === board?.plan.id) {
      submit({finish:id}, run.start);
    }
  };
  el("continue").onclick = () => { el("confirm").hidden=true; };
  el("archive").onchange = () => {el("run").hidden=el("finish").hidden=el("confirm").hidden=true; el("message").textContent=""; refresh();};
  for (const id of ["sort","filter"]) el(id).onchange = () => table(board);
  el("table").onclick = e => {
    const key = e.target.closest("button")?.dataset.key;
    if (key) {
      el("detail").value=key;
      el("detail").dispatchEvent(new Event("change"));
      el("detail").focus();
    }
  };
  el("sections").onclick = e => {
    if (!e.target.dataset.pane) return;
    for (const btn of el("sections").children) {
      const active = btn === e.target;
      btn.setAttribute("aria-pressed",String(active)); el(btn.dataset.pane).hidden = !active;
    }
  };
  window.addEventListener("hashchange",refresh);
  document.addEventListener("visibilitychange",refresh);
  setInterval(refresh,5000);
  refresh();
})();
