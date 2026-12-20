"use strict";

(() => {
  const el = id => document.getElementById("round-" + id);
  const tile = el("tile");
  const pop = el("pop");
  const hasPicks = !!el("picks");
  const chart = el("chart");
  const dollars = new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"});
  const cents = new Intl.NumberFormat("en-US", {maximumFractionDigits:2});
  const clock = opts => new Intl.DateTimeFormat("en-US", {timeZone:tile.dataset.zone, hour:"numeric", minute:"2-digit", ...opts});
  const local = clock({});
  const zoned = clock({timeZoneName:"short"});
  const precise = clock({second:"2-digit"});
  const pad = n => String(n).padStart(2, "0");
  const cash = n => Number.isFinite(n) ? dollars.format(n) : "—";
  const ask = n => Number.isFinite(n) ? cents.format(n) + "¢" : "—";
  function show(id, value) {
    if (el(id).textContent !== value) el(id).textContent = value;
  }

  let frame = null, received = 0, request = null, active = false, offline = false;
  let samples = new Map();
  const serverTime = () => frame.now + performance.now() - received;

  function draw() {
    const width = chart.clientWidth, height = chart.clientHeight;
    if (!width || !height) return;
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    chart.width = Math.round(width * scale);
    chart.height = Math.round(height * scale);
    const ctx = chart.getContext("2d");
    ctx.scale(scale, scale);
    const m = frame?.market;
    el("empty").hidden = !!(m && samples.size);
    if (!m || !samples.size) {
      chart.setAttribute("aria-label", "Waiting for this round’s first Bitcoin price.");
      return;
    }

    const entries = [...samples].sort((a, b) => a[0] - b[0]);
    const values = entries.map(p => p[1]);
    const priceLow = Math.min(...values), priceHigh = Math.max(...values);
    if (m.target != null) values.push(m.target);
    const low = Math.min(...values), high = Math.max(...values);
    const range = Math.max(high - low, 1);
    ctx.font = "11px system-ui, sans-serif";
    const left = Math.ceil(ctx.measureText(cash(high)).width) + 9;
    const right = width - 6, top = 14, bottom = height - 30;
    const x = stamp => left + (right - left) * (stamp - m.open) / (m.close - m.open);
    const y = price => (top + bottom) / 2 - (price - (high + low) / 2) * (bottom - top) / range;
    const line = (x1,y1,x2,y2,color) => {
      ctx.strokeStyle = color;
      ctx.beginPath();
      ctx.moveTo(x1,y1);
      ctx.lineTo(x2,y2);
      ctx.stroke();
    };
    ctx.fillStyle = "#aebfd5";
    ctx.textAlign = "right";
    for (const p of [high, low]) {
      ctx.fillText(cash(p), left - 8, y(p) + 4);
      line(left, y(p), right, y(p), "#223650");
      if (high - low < 0.3) break;
    }
    const steps = width < 320 ? 2 : width < 450 ? 3 : 5;
    for (let i = 0; i <= steps; i++) {
      const stamp = m.open + (m.close - m.open) * i / steps;
      line(x(stamp), 5, x(stamp), bottom + 6, "#223650");
      ctx.textAlign = i === 0 ? "left" : i === steps ? "right" : "center";
      ctx.fillText(local.format(stamp).split(" ")[0], x(stamp), height - 5);
    }
    line(left, bottom + 6, right, bottom + 6, "#31445c");
    if (m.target != null) {
      ctx.setLineDash([5, 4]);
      line(left, y(m.target), right, y(m.target), "#ffbf5d");
      ctx.setLineDash([]);
    }
    const last = entries[entries.length - 1];
    const color = m.target == null ? "#24c6f9" : last[1] >= m.target ? "#5be4b5" : "#ff8897";
    ctx.lineWidth = 2;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.strokeStyle = color;
    ctx.beginPath();
    let previous = null;
    for (const [stamp, price] of entries) {
      if (previous == null || stamp - previous > 1500) ctx.moveTo(x(stamp), y(price));
      ctx.lineTo(x(stamp), y(price));
      previous = stamp;
    }
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(x(last[0]), y(last[1]), 4, 0, 2 * Math.PI);
    ctx.fill();
    chart.setAttribute("aria-label", "Bitcoin price this round, " + cash(priceLow) + " to " + cash(priceHigh) +
      (m.target == null ? "." : ". The dashed gold line is the price to beat."));
  }

  function display() {
    if (!active) return;
    const now = frame ? serverTime() : 0;
    if (frame?.market && now >= frame.market.close) {
      // Keep advancing server time while the next market is loading.
      frame = {now:frame.now, market:null};
      samples.clear();
      draw();
    }
    const m = frame?.market;
    const remaining = m ? Math.ceil((m.close - now) / 1000) : 0;
    show("clock", m ? pad(Math.floor(remaining / 60)) + ":" + pad(remaining % 60) : "--:--");
    const price = m && !offline && frame.price && now - frame.price.at <= 4000 ? frame.price : null;
    const offers = m && !offline && frame.asks && now - frame.asks.at <= 3000 ? frame.asks : null;
    show("state", offline ? "Reconnecting" : !m ? "Between rounds" : price ? "Live" : "Waiting for price");
    el("state").dataset.live = String(!!price);
    show("period", m ? local.format(m.open) + " – " + zoned.format(m.close) : "Waiting for the next 15-minute round");
    show("ticker", m?.ticker || "KXBTC15M");
    show("price", cash(price?.value));
    show("target", cash(m?.target));
    show("average", cash(price?.average));
    show("up", ask(offers?.yes));
    show("down", ask(offers?.no));
    const diff = price && m.target != null ? Math.round(price.value * 100) - Math.round(m.target * 100) : null;
    show("gap", !price ? "Waiting for prices" : diff == null ? "Waiting for target" :
      diff === 0 ? "At the price to beat" : cash(Math.abs(diff) / 100) + (diff > 0 ? " above" : " below"));
    el("gap").dataset.side = diff > 0 ? "up" : diff < 0 ? "down" : "";
    const stamp = frame?.latest;
    show("updated", stamp ? "Last BTC price " + precise.format(stamp) : "Waiting for a price update");
    chart.classList.toggle("round-stale", !price);
    // The private desk uses this same frame and clock for its position labels.
    if (hasPicks && (frame || offline)) tile.dispatchEvent(new CustomEvent("round-display", {
      detail: {market: offline ? null : m, now, offline}
    }));
  }

  async function poll() {
    if (!active || request) return;
    const controller = new AbortController();
    request = controller;
    const timer = setTimeout(() => controller.abort(), 4000);
    const sent = performance.now();
    try {
      const query = frame?.market ? "?since_ms=" + frame.now : "";
      const response = await fetch("/api/current-round" + query, {
        credentials:"same-origin", cache:"no-store", signal:controller.signal,
      });
      if (request !== controller) return;
      if (response.status === 401) return location.assign("/login");
      if (!response.ok) throw new Error();
      const next = await response.json();
      if (request !== controller) return;
      if (next.market?.ticker !== frame?.market?.ticker || next.market?.open !== frame?.market?.open) samples.clear();
      // The server repeats recent seconds to pick up late ticks. Never bridge a missing second.
      for (const [stamp, value] of next.points || []) samples.set(stamp, value);
      next.latest = samples.size ? Math.max(...samples.keys()) : null;
      received = (sent + performance.now()) / 2;
      frame = next;
      offline = false;
      draw();
    } catch {
      if (request === controller) offline = true;
    } finally {
      clearTimeout(timer);
      if (request === controller) {
        request = null;
        display();
      }
    }
  }

  function activate() {
    // The dedicated window has no dashboard tabs.
    if (pop) {
      const home = document.getElementById("today");
      if (!home.hidden) home.prepend(tile);
      else document.getElementById("quiet-results").after(tile);
    }
    active = !document.hidden && !tile.closest("[hidden]");
    if (active) {
      display();
      draw();
      poll();
    } else {
      request?.abort();
      request = null;
    }
  }
  pop?.addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const height = hasPicks ? 730 : 420;
    const windowRef = window.open(pop.href, pop.target, "popup,width=920,height=" + height + ",resizable=yes,scrollbars=yes");
    if (windowRef) {
      event.preventDefault();
      windowRef.focus();
    }
  });
  window.addEventListener("DOMContentLoaded", activate);
  window.addEventListener("hashchange", activate);
  document.addEventListener("visibilitychange", activate);
  new ResizeObserver(draw).observe(chart);
  setInterval(poll, 1000);
  setInterval(display, 250);
})();
