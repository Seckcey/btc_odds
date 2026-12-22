/* Keeps pages current while someone is looking, sends the few buttons, and draws the game. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id), body = document.body;
  const usd = n => "$" + Math.abs(n).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});

  // Old bookmarks used the part after the # to pick a tab. The server never sees it, so it moves here.
  const MOVED = {today: "/", recipes: "/compare/everything", history: "/compare", lab: "/compare/fair", research: "/research", favorites: "/compare/favorites",
    "maker-test": "/compare/wait", details: "/settings#system", settings: "/settings"};
  const old = MOVED[location.hash.slice(1)];
  const door = $("sign-in");
  if (old && door) door.elements.next.value = old.split("#")[0];
  else if (old && old !== "/" && location.pathname === "/") return void location.replace(old);
  if (door) return;

  let trouble = "";
  function problem(text) {
    const box = $("problem");
    if (!box || text === trouble) return;
    trouble = text;
    box.textContent = text;
    box.hidden = !text;
  }
  const signIn = () => location.assign("/login?next=" + encodeURIComponent(location.pathname + location.search));
  async function get(address) {
    const reply = await fetch(address, {credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout?.(12000)});
    if (reply.status === 401 || (reply.redirected && new URL(reply.url).pathname === "/login")) { signIn(); throw new Error("Signed out"); }
    if (!reply.ok) throw new Error("Unavailable");
    return reply;
  }
  async function send(address, data) {
    let reply;
    try {
      reply = await fetch(address, {method: "POST", credentials: "same-origin", signal: AbortSignal.timeout?.(15000),
        headers: {"Content-Type": "application/json", "X-Practice-CSRF": body.dataset.token}, body: JSON.stringify(data)});
    } catch {
      throw new Error("No answer, so it may or may not have been saved. Check the page before you try again.");
    }
    if (reply.status === 401) signIn();
    const answer = await reply.json().catch(() => ({}));
    if (!reply.ok) throw Object.assign(new Error(answer.error || "That did not work. Try again."), {field: answer.field});
    return answer;
  }

  // Each live part is swapped only when the server's copy of it changes. Typing, focus and open details survive.
  const seen = new Map();
  for (const part of document.querySelectorAll("[data-live]")) seen.set(part.id, part.innerHTML);
  let refreshing = false;
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const page = new DOMParser().parseFromString(await (await get(location.pathname + location.search)).text(), "text/html");
      if (page.body.dataset.token) body.dataset.token = page.body.dataset.token;
      // Parts outside the live ones belong to one saved test. When the page moves to another, start over with all of it.
      const whole = document.querySelector("[data-whole]"), now = page.querySelector("[data-whole]");
      if (whole && now && whole.dataset.whole !== now.dataset.whole) return void location.reload();
      for (const part of document.querySelectorAll("[data-live]")) {
        const next = page.getElementById(part.id), focused = part.contains(document.activeElement) ? document.activeElement : null;
        if (!next || seen.get(part.id) === next.innerHTML || focused?.matches("select, input")) continue;
        if ([...part.querySelectorAll("form[data-review] select")].some(pick => pick.value)) continue;
        const open = [...part.querySelectorAll("details[open][id]")].map(d => d.id), mark = focused?.id || focused?.closest("details[id]")?.id;
        const link = focused?.getAttribute("href");
        seen.set(part.id, next.innerHTML);
        part.replaceChildren(...next.childNodes);
        for (const id of open) if ($(id)) $(id).open = true;
        if (focused) (focused.id ? $(mark) : link ? part.querySelector(`a[href="${CSS.escape(link)}"]`) : $(mark)?.querySelector("summary"))?.focus({preventScroll: true});
      }
      // A finished test stops refreshing by itself.
      body.dataset.refresh = page.body.dataset.refresh;
      problem("");
    } catch (error) {
      if (error.message !== "Signed out") problem("Can't reach the site. Trying again.");
    } finally { refreshing = false; }
  }
  let timer;
  function plan() {
    clearTimeout(timer);
    const seconds = Number(body.dataset.refresh);
    if (seconds && !document.hidden) timer = setTimeout(async () => { await refresh(); plan(); }, seconds * 1000);
  }
  document.addEventListener("visibilitychange", async () => { if (!document.hidden && Number(body.dataset.refresh)) await refresh(); plan(); });
  plan();

  document.addEventListener("click", async event => {
    const button = event.target.closest("button[data-post]");
    if (!button) return void popOut(event);
    button.disabled = true;
    try {
      await send(button.dataset.post, JSON.parse(button.dataset.body || "{}"));
      problem("");
      await refresh();
    } catch (error) {
      await refresh();
      problem(error.message);
    }
    if ($(button.id)) { $(button.id).disabled = false; $(button.id).focus({preventScroll: true}); }
  });
  document.addEventListener("submit", async event => {
    const form = event.target.closest("form[data-review]");
    if (!form) return;
    event.preventDefault();
    const pick = form.querySelector("select"), [decision, reason] = pick.value.split("|");
    if (!reason) return void pick.focus();
    try {
      await send("/api/practice/analysts/review", {recipe: form.dataset.review, decision, reason, seen: Number(form.dataset.seen)});
      pick.value = "";
      problem("");
      await refresh();
    } catch (error) { problem(error.message); }
  });
  document.addEventListener("change", event => {
    const pick = event.target.closest("select[data-go]");
    if (!pick) return;
    if (pick.dataset.go) return void location.assign(location.pathname + "?" + new URLSearchParams(new FormData(pick.form)) + pick.dataset.go);
    pick.form.submit();
  });
  function popOut(event) {
    const link = event.target.closest("a[data-pop]");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (window.open(link.href, "apex-paper-game", "popup,width=520,height=520")) event.preventDefault();
  }
  // A link can point inside something folded shut.
  function unfold() {
    const spot = location.hash && $(location.hash.slice(1));
    if (!spot) return;
    for (let box = spot.closest("details"); box; box = box.parentElement.closest("details")) box.open = true;
    spot.scrollIntoView();
  }
  unfold();
  window.addEventListener("hashchange", unfold);

  function wrong(box, form, error, fields) {
    for (const field of form.querySelectorAll("[aria-invalid]")) { field.removeAttribute("aria-invalid"); field.removeAttribute("aria-describedby"); }
    box.hidden = !error;
    box.textContent = error?.message || "";
    const field = error?.field && $(fields[error.field] || error.field);
    if (!field) return;
    for (let fold = field.closest("details"); fold; fold = fold.parentElement.closest("details")) fold.open = true;
    field.setAttribute("aria-invalid", "true");
    field.setAttribute("aria-describedby", box.id);
    return field;
  }

  // Test a recipe
  const make = $("new-test");
  if (make) {
    const slots = [...make.querySelectorAll("[data-slot]")], used = () => slots.filter(s => !s.disabled), box = $("wrong"), start = $("start");
    const whole = text => /^\d+$/.test(text.trim()) ? Number(text) : text.trim();
    const settings = () => ({slots: used().map(s => ({key: s.querySelector("select").value, cash: s.querySelector("[name=cash]").value.trim(),
      size: whole(s.querySelector("[name=size]").value)})), cap: $("cap").value.trim() || null, days: Number($("days").value)});
    let wait, turn = 0;
    async function show() {
      const mine = ++turn;
      try {
        const answer = await send("/api/tests/preview", settings());
        if (mine !== turn) return;
        const rows = answer.slots.map(p => {
          $("new-test").querySelector(`[data-rule="${p.slot}"]`).textContent = p.rule;
          const part = document.createElement("div"), title = document.createElement("h2"), line = document.createElement("p"), result = document.createElement("b"), aside = document.createElement("p");
          title.textContent = (answer.slots.length > 1 ? "Slot " + p.slot + ". " : "") + p.title;
          result.textContent = p.outcome;
          if (p.skip) result.className = "lost";
          line.append(p.lead + " ", result);
          aside.className = "soft";
          aside.textContent = p.cushion;
          part.append(title, line, aside);
          return part;
        });
        if (answer.together) { const line = document.createElement("p"); line.textContent = answer.together; rows.push(line); }
        $("preview").replaceChildren(...rows);
        $("preview").hidden = false;
        wrong(box, make, null, {});
      } catch (error) {
        if (mine !== turn) return;
        $("preview").hidden = true;
        wrong(box, make, error, {});
      }
    }
    const soon = () => { clearTimeout(wait); wait = setTimeout(show, 250); };
    make.addEventListener("input", soon);
    function count(n) {
      slots.forEach((s, i) => { s.hidden = s.disabled = i >= n; });
      slots[0].querySelector("legend").textContent = n === 1 ? "Your recipe" : "Slot 1";
      $("add-slot").hidden = n === slots.length;
      $("drop-slot").hidden = $("sharing").hidden = n === 1;
      soon();
    }
    $("add-slot").addEventListener("click", () => { count(used().length + 1); used().at(-1).querySelector("select").focus(); });
    $("drop-slot").addEventListener("click", () => { count(used().length - 1); if ($("drop-slot").hidden) $("add-slot").focus(); });
    make.addEventListener("submit", async event => {
      event.preventDefault();
      clearTimeout(wait);
      turn++;
      start.disabled = true;
      try {
        // The same ID goes with every try, so a lost answer can never start the test twice.
        const answer = await send("/api/tests", {id: make.dataset.id, ...settings()});
        location.assign(answer.address);
      } catch (error) {
        start.disabled = false;
        (wrong(box, make, error, {}) || start).focus();
      }
    });
    show();  // Going back in the browser restores typed values, so the preview starts from them.
  }

  // Start a Fair test
  const fair = $("fair-form");
  if (fair) {
    const shares = [...fair.querySelectorAll("[data-share]")], used = () => shares.filter(s => !s.disabled);
    const says = () => {
      const n = used().length, cap = $("fair-cap").value.trim();
      $("setup-says").textContent = n + (n === 1 ? " recipe, " : " recipes, ") + (cap ? "$" + cap + " game limit" : "no game limit");
    };
    $("setup-count").addEventListener("change", event => {
      const n = Number(event.target.value), each = Math.floor(100 * Number($("budget").value) / n) / 100;
      shares.forEach((s, i) => {
        s.hidden = s.disabled = i >= n;
        if (Number.isFinite(each)) s.querySelector("[name=cash]").value = each.toFixed(2);
      });
      says();
    });
    $("budget").addEventListener("change", () => { if (used().length === 1) $("share-cash1").value = $("budget").value; });
    fair.addEventListener("input", says);
    fair.addEventListener("submit", async event => {
      event.preventDefault();
      const button = $("fair-start");
      button.disabled = true;
      try {
        const plan = await send("/api/practice/lab", {budget: $("budget").value.trim(), size: Number($("fair-size").value), cap: $("fair-cap").value.trim() || null,
          days: Number($("fair-days").value), baseline: $("baseline").value, challenger: $("challenger").value,
          slots: used().map(s => ({key: s.querySelector("select").value, cash: s.querySelector("[name=cash]").value.trim(), size: Number(s.querySelector("[name=size]").value)}))});
        location.assign("/compare/fair?run=" + plan.id);
      } catch (error) {
        $("fair-start").disabled = false;
        wrong($("fair-wrong"), fair, error, {});
        $("fair-start").focus();
      }
    });
    says();
  }

  // Check a real trade. The figures stay in these boxes and never leave the page.
  const real = $("real");
  if (real) {
    const form = $("real-form"), figures = $("real-figures"), answer = $("real-answer"), clean = e => !e.gap && !e.unknown && !["pending", "held", "unknown", "settling"].includes(e.state);
    const side = s => s === "yes" ? "Up" : "Down", made = n => (n < 0 ? "lost " : "made ") + usd(n);
    let games = {}, asked = 0;
    const clear = () => { form.reset(); shape(); answer.textContent = ""; };
    function shape() {
      figures.hidden = $("real-side").value === "skip";
      for (const field of figures.querySelectorAll("input")) { field.disabled = figures.hidden; field.required = !figures.hidden && field.id !== "real-time"; }
    }
    async function load() {
      const slot = $("real-slot").value, mine = ++asked;
      games = {};
      $("real-game").replaceChildren();
      try {
        const found = await (await get(`/api/practice/lab/${real.dataset.run}/${slot}`)).json();
        if (mine !== asked) return;  // Another slot was picked while this one loaded.
        games = Object.fromEntries(Object.entries(found).filter(([, e]) => clean(e)));
        for (const [ticker, e] of Object.entries(games).sort((a, b) => Date.parse(b[1].end) - Date.parse(a[1].end)))
          $("real-game").add(new Option(new Date(e.end).toLocaleString("en-US", {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}), ticker));
        answer.textContent = $("real-game").options.length ? "" : "No clean, finished games to compare yet.";
      } catch { if (mine === asked) answer.textContent = "The games could not be loaded. Close this and open it again."; }
    }
    real.addEventListener("toggle", () => { if (real.open) load(); });
    $("real-slot").addEventListener("change", load);
    $("real-side").addEventListener("change", shape);
    form.addEventListener("reset", () => setTimeout(() => { shape(); answer.textContent = ""; if (real.open) load(); }));
    form.addEventListener("submit", event => {
      event.preventDefault();
      const e = games[$("real-game").value], bought = $("real-side").value !== "skip", practice = e?.state === "closed";
      if (!e) return void (answer.textContent = "Pick a finished game first.");
      const net = bought ? Number($("real-net").value) : 0, gap = net - Number(e.net || 0), lines = [];
      if (bought && $("real-time").value) {
        const at = new Date($("real-time").value).getTime(), end = Date.parse(e.end);
        if (!(at < end && at >= end - 900000)) return void (answer.textContent = "That time is not inside the game you picked.");
        if (e.at) { const late = (at - Date.parse(e.at)) / 1000; lines.push(`You ordered ${Math.abs(late).toFixed(1)} seconds ${late < 0 ? "before" : "after"} practice did.`); }
      }
      lines.unshift(practice ? `Practice bought ${Number(e.qty)} ${side(e.side)} at ${(e.price * 100).toFixed(2)}¢ and ${made(Number(e.net))}.` : "Practice did not buy.",
        bought ? `You bought ${Number($("real-qty").value)} ${side($("real-side").value)} at ${Number($("real-price").value).toFixed(2)}¢ and ${made(net)}.` : "You did not buy.",
        Math.abs(gap) < .005 ? "You both ended up even." : `You did ${usd(gap)} ${gap > 0 ? "better" : "worse"} than practice.`);
      if (bought && practice) {
        const fee = Number($("real-fees").value) - Number(e.fee || 0);
        if (Math.abs(fee) >= .005) lines.push(`Your fees were ${usd(fee)} ${fee > 0 ? "higher" : "lower"}.`);
      }
      answer.textContent = lines.join(" ");
    });
    window.addEventListener("pagehide", clear);
    window.addEventListener("pageshow", event => { if (event.persisted) clear(); });
    shape();
  }
})();
