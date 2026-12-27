"use strict";
(() => {
  const by = name => document.getElementById("aw-" + name);
  const text = (name, value) => {
    if (by(name).textContent !== value) by(name).textContent = value;
  };
  const clock = new Intl.DateTimeFormat("en-US", {
    timeZone:"America/Los_Angeles", hour:"numeric",minute:"2-digit",second:"2-digit",timeZoneName:"short"
  });
  const at = stamp => clock.format(new Date(stamp * 1000));
  const historyDate = new Intl.DateTimeFormat("en-US", {timeZone:"America/Los_Angeles",month:"short",day:"numeric"});
  const root = document.getElementById("astra");
  let noticeKey, previous = {topic:"help",slot:0}, polling, turn = 0;
  let compareRequest, askRequest, lastTable, healthy = false;
  const sign = value => value?.startsWith("+") ? "positive" : value?.startsWith("−") ? "negative" : "";
  function options(id, items) {
    const select = by(id);
    const key = JSON.stringify(items);
    if (select.dataset.items === key) return;
    const picked = select.value;
    select.replaceChildren(...items.map(([value,label]) => new Option(label,value)));
    select.dataset.items = key;
    if (items.some(([value]) => value === picked)) select.value = picked;
  }
  function emptyTable(message) {
    lastTable = null;
    by("rows").replaceChildren();
    text("window",message);
  }
  function renderTable(data) {
    if (!data) return emptyTable("No confirmed comparison is available for this round.");
    const key = JSON.stringify(data);
    if (key === lastTable) return;
    lastTable = key;
    const scopes = Object.entries(data.scopes).sort(([a],[b]) => {
      const order = ["desk","1","2","3","4","market"];
      return order.indexOf(a)-order.indexOf(b);
    });
    options("scope",scopes);
    const older = Object.entries(data.ends).sort(([a],[b]) => Number(b)-Number(a)).slice(1);
    options("end",[["0","Current round"], ...older]);
    text("which",data.latest ? "Current" : "Selected");
    const prior = data.prior ? data.prior.time : "No earlier record";
    text("window",prior+" → "+data.selected.time+" · "+(data.state || "No record"));
    const rows = data.rows.map(values => {
      const tr = document.createElement("tr");
      values.forEach((value,i) => {
        const cell = document.createElement(i ? "td" : "th");
        if (!i) cell.scope = "row";
        cell.textContent = value;
        if (["Round gain / loss","Before fees","Closed profit"].includes(values[0])) cell.className = sign(value);
        tr.append(cell);
      });
      return tr;
    });
    by("rows").replaceChildren(...rows);
  }
  async function refreshComparison(changed=false) {
    if (changed) {
      compareRequest?.abort();
      compareRequest = null;
      emptyTable("Checking this round…");
    }
    if (!healthy) return emptyTable("Waiting for a fresh desk update.");
    if (by("comparison").hidden || compareRequest) return;
    const controller = new AbortController();
    compareRequest = controller;
    const timer = setTimeout(() => controller.abort(), 4200);
    const params = new URLSearchParams({scope:by("scope").value,end:by("end").value});
    try {
      const r = await fetch("/api/astra/rounds?"+params,{cache:"no-store",signal:controller.signal});
      if (!r.ok || r.redirected) throw Error();
      const result = await r.json();
      if (compareRequest === controller) renderTable(result.comparison);
    } catch {
      if (compareRequest === controller) emptyTable("Round history unavailable. Waiting for an update.");
    } finally {
      clearTimeout(timer);
      if (compareRequest === controller) compareRequest = null;
    }
  }
  by("compare").addEventListener("click", () => {
    const panel = by("comparison");
    panel.hidden = !panel.hidden;
    by("compare").setAttribute("aria-expanded",String(!panel.hidden));
    text("compare",panel.hidden ? "Compare rounds" : "Hide comparison");
    refreshComparison(true);
  });
  for (const id of ["scope","end"]) by(id).addEventListener("change",() => refreshComparison(true));
  function show(data) {
    const s = data.summary;
    healthy = !!s;
    text("previous",s?.previous ?? "—");
    text("change",s?.gain ?? "—");
    by("change").className = sign(s?.gain);
    text("opening",s?.opening ?? "—");
    if (healthy) refreshComparison();
    else {
      compareRequest?.abort();
      compareRequest = null;
      emptyTable("Waiting for a fresh desk update.");
    }
    const problem = data.issues.length > 0 || !s;
    root.dataset.state = problem ? "alert" : !s.feeds ? "waiting" : "ok";
    text("health", !data.checked ? "Watch offline" : problem ? s ? data.issues.length + (data.issues.length === 1 ? " needs you" : " need you") : "Check the desk" :
         !s.feeds ? "Waiting for prices" : "All clear");
    text("time", data.checked ? "Checked " + at(data.checked) : "No current update");
    const issueKey = JSON.stringify(data.issues);
    if (by("issues").dataset.shown !== issueKey) {
      by("issues").dataset.shown = issueKey;
      by("issues").replaceChildren(...data.issues.map(issue => {
        const row = document.createElement("li");
        row.textContent = issue;
        return row;
      }));
    }
    for (const key of ["cash","risk","net"]) text(key,s?.[key] ?? "—");
    by("net").className = !s ? "" : s.net.startsWith("-") ? "negative" : "positive";
    text("trades", s ? s.running + " running · " + s.count + " open · " + s.pending + " pending" +
         (s.pending ? " (" + s.reserved + " reserved)" : "") + " · " + s.wins + " of " + s.trades + " won, all time" : "");
    text("note", !s ? "" : s.together ? "At least two picks are on the same side this round. They can lose together." :
         s.count ? "Open trades can still change the result." : "No open trades right now.");
    const key = JSON.stringify([!!data.checked,data.notices]);
    if (noticeKey !== key) {
      noticeKey = key;
      text("count",data.notices.length ? "(" + data.notices.length + ")" : "");
      const items = data.notices.map(n => {
        const row = document.createElement("li");
        row.textContent = historyDate.format(new Date(n.at * 1000)) + " · " + at(n.at) + " · " + n.text;
        return row;
      });
      if (!items.length) {
        const empty = document.createElement("li");
        empty.textContent = data.checked ? "No past alerts." : "Alert history is unavailable.";
        items.push(empty);
      }
      by("events").replaceChildren(...items);
    }
  }

  function offline() {
    show({summary:null,checked:null,issues:["No fresh monitor data. Check the trading desk."],notices:[]});
  }
  async function refreshWatch() {
    if (document.hidden || polling) return;
    const controller = new AbortController();
    polling = controller;
    const timer = setTimeout(() => controller.abort(), 4500);
    try {
      const response = await fetch("/api/astra/watch", {cache:"no-store",signal:controller.signal});
      if (polling !== controller) return;
      if (response.redirected || response.status === 401) return location.assign("/signin");
      if (!response.ok) throw Error();
      const data = await response.json();
      if (polling === controller) show(data);
    } catch {
      if (polling === controller) offline();
    } finally {
      clearTimeout(timer);
      if (polling === controller) polling = null;
    }
  }
  function addMessage(kind, message, checked) {
    const area = by("log");
    const line = document.createElement("div");
    line.className = "aw-" + kind;
    line.textContent = message;
    if (checked) {
      const t = document.createElement("small");
      t.textContent = "Snapshot · " + at(checked);
      line.append(t);
    }
    area.append(line);
    while (area.childElementCount > 20) area.firstElementChild.remove();
    area.scrollTop = area.scrollHeight;
  }
  const controls = root.querySelectorAll("[data-ask], #aw-ask button");
  function busy(on) {
    for (const button of controls) button.disabled = on;
    by("log").setAttribute("aria-busy", String(on));
  }
  function reset() {
    turn++;
    askRequest?.abort();
    askRequest = null;
    previous = {topic:"help",slot:0};
    by("log").replaceChildren();
    by("ask").reset();
    busy(false);
    addMessage("reply","I can explain your trades and flag problems. Try asking what Slot 1 needs to win.");
  }
  by("clear").addEventListener("click", reset);
  for (const b of root.querySelectorAll("[data-ask]")) {
    b.addEventListener("click", () => {
      by("question").value = b.dataset.ask;
      by("ask").requestSubmit();
    });
  }
  by("ask").addEventListener("submit", async event => {
    event.preventDefault();
    const question = by("question").value.trim();
    if (!question || by("log").getAttribute("aria-busy") === "true") return;
    const id = ++turn;
    const body = new FormData(by("ask"));
    body.set("topic",previous.topic);
    body.set("slot",String(previous.slot));
    by("question").value = "";
    busy(true);
    addMessage("question",question);
    const controller = new AbortController();
    askRequest = controller;
    const timer = setTimeout(() => controller.abort(),4000);
    try {
      const r = await fetch("/api/astra/ask",{method:"POST",body,cache:"no-store",signal:controller.signal});
      if (id !== turn) return;
      if (r.redirected || r.status === 403) return location.assign("/signin");
      if (!r.ok) throw Error();
      const reply = await r.json();
      if (id !== turn) return;
      if (reply.context) previous = reply.context;
      addMessage("reply",reply.text,reply.checked);
    } catch {
      if (id === turn) addMessage("reply","Chat is unavailable. The monitor checks the desk independently.");
    } finally {
      clearTimeout(timer);
      if (id === turn) {
        askRequest = null;
        busy(false);
      }
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      polling?.abort();
      polling = null;
      offline();
    } else refreshWatch();
  });
  reset();
  refreshWatch();
  setInterval(refreshWatch, 4000);
})();
