/* The game panel: a countdown, the Bitcoin line on chart paper, and what your tests bought. */
(() => {
  "use strict";
  const board = document.getElementById("board");
  if (!board) return;
  const $ = id => document.getElementById(id), chart = $("chart"), NS = "http://www.w3.org/2000/svg", GAME = 900000;
  const usd = n => "$" + Math.abs(n).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  let state = null, points = [], ticker = "", offset = 0, heard = 0, last = "", spoken = 0;
  const say = (id, text) => { const node = $(id); if (node.textContent !== text) node.textContent = text; };

  function draw(parent, tag, attributes, text) {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, v);
    if (text) node.textContent = text;
    parent.append(node);
    return node;
  }
  function wait(text) {
    if (last === text) return;
    last = text;
    const box = document.createElement("div"), line = document.createElement("span");
    box.className = "wait";
    line.textContent = text;
    box.append(line);
    chart.replaceChildren(box);
  }
  const clock = at => new Date(at).toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit", second: "2-digit", timeZone: board.dataset.zone});
  function paint(now) {
    const m = state.market, wide = chart.clientWidth, high = chart.clientHeight;
    if (!wide || !high) return;
    if (!points.length) return wait("Waiting for the first Bitcoin price of this game");
    const target = m.target == null ? null : Number(m.target), values = points.map(p => p[1]);
    let low = Math.min(...values, target ?? Infinity), top = Math.max(...values, target ?? -Infinity);
    const room = Math.max((top - low) * .22, 12);
    low -= room; top += room;
    const x = t => wide * (t - m.open) / GAME, y = v => high * (top - v) / (top - low), at = points.at(-1), nowX = x(at[0]), nowY = y(at[1]), old = now - at[0] > 10000;
    const mark = [wide, high, points.length, at, target, state.marks.length, state.price?.value, old].join();
    if (mark === last) return;
    last = mark;
    const svg = document.createElementNS(NS, "svg"), line = target == null ? null : y(target), small = wide < 520;
    svg.setAttribute("viewBox", `0 0 ${wide} ${high}`);
    svg.setAttribute("role", "img");
    if (line != null) {
      draw(svg, "rect", {class: "above", width: wide, height: line});
      draw(svg, "rect", {class: "below", y: line, width: wide, height: high - line});
    }
    draw(svg, "rect", {class: "last", x: x(m.close - 60000), width: wide - x(m.close - 60000), height: high});
    let grid = "";
    for (let i = 1; i < 15; i++) grid += `M${wide * i / 15} 0V${high}`;
    for (let i = high / 8; i < high; i += high / 8) grid += `M0 ${i}H${wide}`;
    draw(svg, "path", {class: "grid", d: grid});
    // Labels move out of each other's way. The current price keeps its spot and the rest give up theirs.
    const taken = [];
    function label(text, left, base, kind, anchor = "start", must = false) {
      const size = kind === "strong" ? 15 : 13, width = text.length * size * .56, from = anchor === "end" ? left - width : left;
      const box = [from - 3, base - size, from + width + 3, base + 5];
      if (!must && (box[0] < 0 || box[2] > wide || box[1] < 0 || box[3] > high || taken.some(t => box[0] < t[2] && box[2] > t[0] && box[1] < t[3] && box[3] > t[1]))) return false;
      taken.push(box);
      draw(svg, "text", {x: left, y: base, class: kind, "text-anchor": anchor}, text);
      return true;
    }
    if (line != null) draw(svg, "path", {class: "target", d: `M0 ${line}H${wide}`});
    let path = "";
    points.forEach((p, i) => { path += (i && p[0] - points[i - 1][0] <= 5000 ? "L" : "M") + x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1); });
    draw(svg, "path", {class: "price", d: path});
    // The current price sits where it covers the least of its own line.
    const flip = nowX > wide - 150, side = flip ? "end" : "start", edge = nowX + (flip ? -12 : 12), gap = target == null ? null : at[1] - target;
    const inside = v => Math.min(Math.max(v, 18), high - 26), from = flip ? edge - 140 : edge, spots = points.map(p => [x(p[0]), y(p[1])]);
    const covers = base => spots.filter(([a, b]) => a > from && a < from + 140 && b > base - 18 && b < base + 24).length + (line != null && line > base - 16 && line < base + 22 ? 30 : 0);
    const nowBase = [nowY - 6, nowY - 34, nowY + 30, nowY - 60, nowY + 56, 40, high - 40].map(inside).reduce((best, base) => covers(base) < covers(best) ? base : best);
    label((old ? "" : "Now ") + usd(at[1]), edge, nowBase, "strong", side, true);
    if (old) label("at " + clock(at[0]), edge, nowBase + 18, "quiet-text", side, true);
    else if (gap != null) label(usd(gap) + (gap < 0 ? " below" : " above"), edge, nowBase + 18, gap < 0 ? "down" : "up", side, true);
    if (line != null) {
      const text = "To beat " + usd(target);
      [[wide - 8, line - 7, "end"], [wide - 8, line + 18, "end"], [8, line - 7, "start"], [8, line + 18, "start"]].some(([a, b, c]) => label(text, a, b, "gold", c));
      label("Up wins above the line", 8, 18, "up");
      label("Down wins below it", 8, high - 10, "down");
    }
    for (const bought of state.marks) {
      let near = points[0];
      for (const p of points) if (p[0] <= bought.at) near = p; else break;
      const bx = x(bought.at), by = y(near[1]), dot = draw(svg, "circle", {class: "buy", cx: bx, cy: by, r: 5});
      draw(dot, "title", {}, bought.recipe + ". " + bought.text);
      [[bx - 10, by - 12, "end"], [bx - 10, by + 22, "end"], [bx + 10, by + 24, "start"], [bx + 10, by - 14, "start"]].some(([a, b, c]) => label(bought.text, a, b, "strong", c));
    }
    draw(svg, "circle", {class: "dot", cx: nowX, cy: nowY, r: 5});
    if (!small) label("The last minute's average decides", x(m.close - 60000) - 8, high - 10, "quiet-text", "end");
    if (now - spoken > 15000 || !chart.dataset.said) {
      spoken = now;
      const is = old ? "At " + clock(at[0]) + " Bitcoin was " : "Bitcoin is ";
      chart.dataset.said = (gap == null ? is + usd(at[1]) + ". The price to beat is not posted yet." : is + usd(at[1]) + ", " + usd(gap) + (gap < 0 ? " below" : " above") + " the price to beat.") +
        state.marks.map(b => " " + b.recipe + ": " + b.text + ".").join("");
    }
    svg.setAttribute("aria-label", chart.dataset.said);
    chart.replaceChildren(svg);
  }
  function show() {
    if (!state) return;
    const now = Date.now() + offset, m = state.market, quiet = Date.now() - heard > 6000;
    const costs = (up, down) => { say("up", up); say("down", down); };
    const cost = n => n == null ? "None" : (Math.round(n * 10) / 10) + "¢";
    if (!m || now >= m.close) {
      say("clock", "No game");
      say("ends", state.online && !quiet ? "Waiting for the next game" : "Prices are not coming in");
      costs("–", "–");
      say("note", "Each contract pays $1 if it's right.");
      return wait(state.online && !quiet ? "The next game will show up here by itself" : "Recipe tests are not reporting, so there is nothing to draw");
    }
    const left = Math.max(0, Math.ceil((m.close - now) / 1000));
    say("clock", Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0") + " left");
    say("ends", "Game ends " + state.ends);
    const fresh = state.quote && now - state.quote.at <= 5000 && !quiet;
    costs(fresh ? cost(state.quote.yes) : "Paused", fresh ? cost(state.quote.no) : "Paused");
    say("note", !fresh ? "Up and Down prices have paused here." : m.target == null ? "Price to beat not posted yet." : !state.price || now - state.price.at > 10000 ? "Bitcoin's price has paused." : "Each contract pays $1 if it's right.");
    if ($("bought")) {
      const lines = state.marks.map(b => b.recipe + ". " + b.text + ".");
      if ($("bought").dataset.now !== lines.join()) {
        $("bought").dataset.now = lines.join();
        $("bought").replaceChildren(...lines.map(text => Object.assign(document.createElement("li"), {textContent: text})));
      }
    }
    paint(now);
  }
  let busy = false;
  async function poll() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      // Ask again for the last ten seconds, because a price can be saved after a newer one.
      const query = new URLSearchParams({since: points.length ? Math.max(0, points.at(-1)[0] - 10000) : 0});
      if (board.dataset.watch) query.set("test", board.dataset.watch);
      const reply = await fetch("/api/game?" + query, {credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout?.(8000)});
      if (reply.status === 401) return void location.assign("/login?next=" + encodeURIComponent(location.pathname + location.search));
      if (!reply.ok) throw new Error();
      const data = await reply.json();
      if ((data.market?.ticker || "") !== ticker) {
        ticker = data.market?.ticker || "";
        // The first answer may have asked for too little of a new game, so ask again from the start.
        const again = points.length > 0;
        points = [];
        if (again && ticker) { busy = false; return poll(); }
      }
      points = [...new Map([...points, ...data.points])].sort((a, b) => a[0] - b[0]);
      state = data;
      heard = Date.now();
      offset = data.now - heard;
    } catch { /* The panel says prices paused after a few seconds without an answer. */ } finally { busy = false; }
    show();
  }
  setInterval(show, 250);
  setInterval(poll, 1000);
  document.addEventListener("visibilitychange", poll);
  new ResizeObserver(show).observe(chart);
  poll();
})();
