/* The new site on site_demo.py, on isolated loopback with invented prices.
   node site_browser.cjs ENGINE pages phone|desktop light|dark   every page: fits, readable, big enough to tap, no errors. Saves pictures in /out.
   node site_browser.cjs ENGINE tasks phone|desktop              a first visit: old bookmarks, start a test, read a result, find a failed game, keyboard.
   Run the task checks one at a time. They share one sample account. */
const pw = require("playwright");
const assert = require("node:assert/strict");
const [, , engine = "chromium", part = "pages", kind = "desktop", look = "light"] = process.argv;
const site = "http://127.0.0.1:8110", DONE = "d0".repeat(12), SOLO = "50".repeat(12), PAIR = "2a".repeat(12), OLD = "0d".repeat(12), phone = kind === "phone";
const PAGES = [["my-tests", "/"], ["new-test", "/tests/new"], ["test", "/tests/" + PAIR], ["finished-test", "/tests/" + DONE], ["old-test", "/tests/" + OLD], ["compare", "/compare"], ["everything", "/compare/everything"], ["recipe", "/compare/recipes/settle"],
  ["fair", "/compare/fair"], ["favorites", "/compare/favorites"], ["favorite", "/compare/favorites/forward/gap250_pct10"],
  ["cheap-leaders", "/compare/value"], ["cheap-leader", "/compare/value/build_up"], ["wait", "/compare/wait"], ["games", "/games"], ["game", null],
  ["research", "/research"], ["settings", "/settings"], ["round", "/round"]];

// Runs inside the page. Opens everything folded, then measures each piece of text against what is really behind it.
function measure() {
  const shown = e => e.getClientRects().length && getComputedStyle(e).visibility !== "hidden" && !e.closest(".sr, .skip");
  const color = text => { const n = text.match(/[\d.]+/g).map(Number); return [n[0], n[1], n[2], n[3] ?? 1]; };
  const over = (top, under) => top.slice(0, 3).map((v, i) => v * top[3] + under[i] * (1 - top[3])).concat(1);
  const light = c => c.slice(0, 3).map(v => (v /= 255) <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4).reduce((a, v, i) => a + v * [.2126, .7152, .0722][i], 0);
  const ratio = (a, b) => { const [x, y] = [light(a), light(b)].sort((m, n) => n - m); return (x + .05) / (y + .05); };
  const behind = e => { const layers = []; for (let at = e; at; at = at.parentElement) layers.push(color(getComputedStyle(at).backgroundColor)); return layers.reverse().reduce((under, layer) => over(layer, under), [255, 255, 255, 1]); };
  for (const fold of document.querySelectorAll("details")) fold.open = true;
  const faint = [], small = [], nameless = [];
  let lowest = 99;
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const e = walk.currentNode.parentElement, text = walk.currentNode.data.trim();
    if (!text || !shown(e) || e.closest("script, style, option, :disabled")) continue;
    const css = getComputedStyle(e), back = behind(e), ink = over(color(e instanceof SVGElement ? css.fill : css.color), back), size = parseFloat(css.fontSize);
    const found = ratio(ink, back), need = size >= 24 || size >= 18.66 && Number(css.fontWeight) >= 700 ? 3 : 4.5;
    lowest = Math.min(lowest, found);
    if (found < need) faint.push(text.slice(0, 30) + " " + found.toFixed(2));
  }
  for (const e of document.querySelectorAll("button, select, input:not([type=hidden]), summary, .act, .quiet, nav a")) {
    if (!shown(e)) continue;
    if (e.getBoundingClientRect().height < 40) small.push(e.id || e.textContent.trim().slice(0, 25));
    if (!(e.labels?.length || e.getAttribute("aria-label") || e.textContent.trim())) nameless.push(e.id || e.outerHTML.slice(0, 60));
  }
  const ids = [...document.querySelectorAll("[id]")].map(e => e.id);
  return {faint, small, nameless, lowest: Number(lowest.toFixed(2)), over: document.documentElement.scrollWidth - innerWidth, h1: document.querySelectorAll("h1").length,
    twice: ids.filter((id, i) => ids.indexOf(id) !== i)};
}

(async () => {
  const browser = await pw[engine].launch(engine === "chromium" ? {args: ["--no-sandbox"]} : {});
  try {
    const context = await browser.newContext({viewport: phone ? {width: 390, height: 844} : {width: 1280, height: 860}, timezoneId: "America/Los_Angeles"});
    const page = await context.newPage(), errors = [];
    page.setDefaultTimeout(15000);
    // WebKit reports a page's own request as this error when the test leaves the page before the answer arrives.
    const left = e => engine === "webkit" && e.message.startsWith("/" + new URL(site).host + "/api/") && e.message.endsWith("due to access control checks.");
    page.on("pageerror", e => { if (!left(e)) errors.push(e.message); });
    // The task check sends one wrong size on purpose, and the browser notes that answer as an error.
    const meant = m => part === "tasks" && /status of 400/.test(m.text()) && /\/api\/tests(\/preview)?$/.test(m.location().url);
    page.on("console", m => m.type() === "error" && !meant(m) && !(taking && /^Refused to apply a stylesheet/.test(m.text())) && errors.push(m.text()));
    // While it takes a picture, WebKit's test driver adds a style of its own, and the page rightly refuses it.
    let taking = false;
    const picture = async (name, more = {}) => { taking = true; await page.screenshot({path: `/out/${engine}-${kind}-${look}-${name}.png`, ...more}); await page.waitForTimeout(100); taking = false; };
    page.on("request", r => { if (!r.url().startsWith(site) && !/^(data|blob):/.test(r.url())) errors.push("left the site: " + r.url()); });
    const signIn = async () => { await page.fill("#username", "tester"); await page.fill("#password", "sample-only-password"); await page.click("button.act"); };
    const at = path => page.waitForURL(url => url.pathname + url.search === path);

    if (part === "pages") {
      await page.goto(site + "/login");
      const door = await page.evaluate(measure);
      assert.deepEqual([door.faint, door.over > 0], [[], false], "sign-in page");
      await picture("sign-in");
      await signIn(); await at("/");
      if (look === "dark") { await page.click(".look button"); await page.waitForSelector("html[data-look=dark]"); }
      const failed = [];
      let lowest = 99;
      for (const [name, path] of PAGES) {
        if (path) await page.goto(site + path);
        else { await page.goto(site + "/games"); await page.locator("#games a.when").first().click(); await page.waitForURL(/\/games\/KXBTC15M/); }
        await page.waitForTimeout(["my-tests", "test", "round"].includes(name) ? 1500 : 300);
        await picture(name, {fullPage: name !== "round"});
        const found = await page.evaluate(measure);
        await page.waitForTimeout(250);  // Opening a fold can load something. Let it finish before leaving.
        lowest = Math.min(lowest, found.lowest);
        if (found.faint.length || found.small.length || found.nameless.length || found.twice.length || found.over > 0 || found.h1 !== 1) failed.push([name, found]);
      }
      assert.deepEqual(failed, [], JSON.stringify(failed));
      console.log(engine, kind, look, `PASS ${PAGES.length + 1} pages, lowest contrast ${lowest}`);
    } else {
      const notes = [];
      // An old bookmark, before signing in and after.
      await page.goto(site + "/#lab"); await page.waitForURL(/\/login/); await signIn(); await page.waitForURL(/\/compare\/fair/);
      for (const [old, now] of [["today", "/"], ["recipes", "/compare/everything"], ["history", "/compare"], ["research", "/research"], ["favorites", "/compare/favorites"], ["maker-test", "/compare/wait"], ["details", "/settings"], ["settings", "/settings"]]) {
        await page.goto("about:blank"); await page.goto(site + "/#" + old); await page.waitForURL(url => url.pathname === now);
      }
      notes.push("old bookmarks");
      // Start a test with the keyboard only.
      const press = async (want, most = 60) => {
        for (let n = 0; n < most; n++) {
          await page.keyboard.press("Tab");
          const found = await page.evaluate(want => { const e = document.activeElement, ring = getComputedStyle(e);
            return {hit: e.matches(want), ring: ring.outlineStyle !== "none" && parseFloat(ring.outlineWidth) >= 2 || e === document.body, what: e.outerHTML.slice(0, 80)}; }, want);
          assert(found.ring, "no focus ring on " + found.what);
          if (found.hit) return;
        }
        assert.fail("Tab never reached " + want);
      };
      await page.goto(site + "/");
      await page.keyboard.press("Tab"); assert.equal(await page.evaluate(() => document.activeElement.className), "skip");
      await page.keyboard.press("Enter");
      await press("a.act[href='/tests/new']"); await page.keyboard.press("Enter"); await at("/tests/new");
      await press("#key1"); await page.keyboard.type("Wait for the"); await press("#cash1"); await page.keyboard.press("Control+a"); await page.keyboard.type("50");
      await press("#size1"); await page.keyboard.press("Control+a"); await page.keyboard.type("0");
      await press("#start"); await page.keyboard.press("Enter");
      await page.waitForSelector("#wrong:not([hidden])");
      assert.equal(await page.evaluate(() => document.activeElement.id), "size1", "the wrong field gets the focus");
      await page.keyboard.press("Control+a"); await page.keyboard.type("5");
      await page.waitForFunction(() => /\$/.test(document.getElementById("preview").textContent) && !document.getElementById("preview").hidden);
      const promise = await page.locator("#preview").innerText();
      await press("#start"); await page.keyboard.press("Enter"); await page.waitForURL(/\/tests\/[a-f0-9]{24}$/);
      notes.push("start a test: " + promise.replace(/\s+/g, " "));
      const mine = new URL(page.url()).pathname;
      await page.waitForFunction(() => document.getElementById("stop")?.textContent === "Cancel this test");
      await press("#stop"); await page.keyboard.press("Enter");
      await page.waitForFunction(() => !document.getElementById("stop"), null, {timeout: 30000});
      notes.push("cancel it");
      // Its latest decision, and the result in dollars.
      await page.goto(site + "/"); assert(await page.locator(`a[href="/tests/${SOLO}"]`).count());
      await page.click(`a[href="/tests/${SOLO}"]`); await at("/tests/" + SOLO);
      const now = await page.locator("#slots .now").innerText(), newest = await page.locator("#games li").first().innerText(), total = await page.locator("#summary .net").innerText();
      assert.match(now, /This game: \S+/); assert.match(total, /^(Made|Lost) \$\d+\.\d\d$|^Even/);
      notes.push("latest decision: " + now.replace(/\s+/g, " "), "newest game: " + newest.replace(/\s+/g, " "), "result: " + total);
      // A failed game, and why.
      await page.click(".tabs a[href='/games']"); await at("/games");
      await page.locator("#games a.when").first().click(); await page.waitForURL(/\/games\/KXBTC15M/);
      assert.match(await page.locator("main").innerText(), /This game failed\./);
      notes.push("failed game: " + (await page.locator("main .lead + p").innerText()));
      // An analyst switch, there and back.
      await page.click(".tabs a[href='/settings']"); await at("/settings");
      const flip = page.locator("[role=switch]").first(), id = await flip.getAttribute("id"), was = await flip.getAttribute("aria-checked"), other = was === "true" ? "false" : "true";
      await flip.focus(); await page.keyboard.press("Space"); await page.waitForSelector(`[id="${id}"][aria-checked=${other}]`);
      assert.equal(await page.evaluate(() => document.activeElement.id), id, "focus stays on the switch");
      await page.keyboard.press("Space"); await page.waitForSelector(`[id="${id}"][aria-checked=${was}]`);
      notes.push("analyst switch");
      // A saved Fair test.
      await page.click(".tabs a[href='/compare']"); await page.click(".sections a[href='/compare/fair']"); await at("/compare/fair");
      if (await page.locator("#run option").count() > 1) { await page.selectOption("#run", {index: 1}); await page.waitForURL(/run=/); }
      assert.match(await page.locator("#fair .lead").innerText(), /\w/);
      notes.push("saved Fair test: " + await page.locator("#fair .lead").innerText());
      // The whole list: sort it, flip it, and keep that order while the page refreshes.
      await page.goto(site + "/compare/everything");
      const list = () => page.locator("#everything tbody tr").evaluateAll(rows => rows.map(r => ({name: r.querySelector("th a").textContent, trades: Number(r.querySelector("[data-label=Trades]").textContent)})));
      const same = (a, b) => assert.deepEqual(a.map(r => r.name), b.map(r => r.name)), refreshed = await list();
      assert.equal(refreshed.length, 33);
      // The headings a phone hides are not keyboard stops there.
      assert.equal(await page.locator("#everything thead a:visible").count(), kind === "phone" ? 0 : 9);
      if (kind === "phone") { await page.selectOption("#sort", "trades"); await page.waitForURL(/sort=trades/); }
      else { await page.click("#everything thead a[href*='sort=trades']"); await page.waitForURL(/sort=trades/); assert.match(await page.locator("th[aria-sort=descending]").innerText(), /^Trades\s+↓$/); }
      const most = await list();
      assert(most.every((r, i) => !i || most[i - 1].trades >= r.trades) && most[0].trades > most.at(-1).trades, "most trades first");
      await page.click(kind === "phone" ? ".only-narrow a" : "th[aria-sort] a"); await page.waitForURL(/back=1/);
      const fewest = await list();
      assert(fewest.every((r, i) => !i || fewest[i - 1].trades <= r.trades), "fewest trades first");
      await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); await page.waitForTimeout(600);
      same(await list(), fewest);
      notes.push("sort all 33 recipes: " + most[0].name + " traded most, " + fewest[0].name + " least");
      await page.goto(site + "/compare/fair");
      // When the page moves on to another test, the parts below it come along.
      await page.evaluate(() => { document.querySelector("[data-whole]").dataset.whole = "another"; window.before = true; document.dispatchEvent(new Event("visibilitychange")); });
      await page.waitForFunction(() => !window.before && document.querySelector("[data-whole]").dataset.whole === document.getElementById("real").dataset.run);
      // Check a real trade: Clear goes back to the first slot, and its games come with it. A slow answer for another slot is dropped.
      const runs = await page.locator("#run option").evaluateAll(all => all.map(o => o.value));
      for (const run of runs) { await page.goto(site + "/compare/fair?run=" + run); if (await page.locator("#real-slot option").count() > 1) break; }
      const trades = slot => ({at0: {end: "2026-12-20T10:00:00Z", state: "closed", side: "yes", qty: "5", price: slot === "slot1" ? ".91" : ".92", net: ".40", fee: ".02"}});
      let slow = 0;
      await page.route(/\/api\/practice\/lab\/[^/]+\/slot\d$/, async route => {
        const slot = route.request().url().split("/").at(-1);
        if (slot === "slot2") await new Promise(done => setTimeout(done, slow));
        await route.fulfill({json: trades(slot)});
      });
      const says = async want => { await page.waitForFunction(() => document.querySelectorAll("#real-game option").length === 1); await page.click("#real-form .act"); assert.match(await page.locator("#real-answer").innerText(), want); };
      await page.click("#real > summary"); await says(/91\.00¢/);
      await page.selectOption("#real-slot", "slot2"); await says(/92\.00¢/);
      await page.click("#real-form button[type=reset]"); await page.waitForTimeout(300); await says(/91\.00¢/);
      slow = 600;
      await page.selectOption("#real-slot", "slot2"); await page.selectOption("#real-slot", "slot1"); await page.waitForTimeout(900); await says(/91\.00¢/);
      notes.push("check a real trade");
      // The chart: a price saved late still joins the line, and Up and Down go blank five seconds after their own time.
      const opened = Math.floor(Date.now() / 900000) * 900000;
      let point = 0, frozen = 0;
      const chart = await context.newPage();
      await chart.route(/\/api\/game\?/, async route => {
        const now = Date.now(), since = Number(new URL(route.request().url()).searchParams.get("since")), line = [[now - 8000, 100], [now - 1000, 101]];
        if (point++) line.push([frozen, 100.5]); else frozen = now - 4000;
        if (point > 2) return route.abort();
        await route.fulfill({json: {online: true, now, market: {ticker: "T", open: opened - 60000, close: opened + 840000 + 900000, target: 100}, price: {at: now, value: 101}, fresh: true,
          quote: {at: now - 3500, yes: 91, no: 10}, points: line.filter(p => p[0] > since), marks: [], ends: "1:00 PM"}});
      });
      await chart.goto(site + "/round");
      await chart.waitForFunction(() => document.getElementById("up").textContent === "91¢");
      const quoted = Date.now();
      await chart.waitForFunction(at => document.querySelector("#chart .price")?.getAttribute("d").split(/[ML]/).length === 6, null);
      await chart.waitForFunction(() => document.getElementById("up").textContent === "Paused", null, {timeout: 6000});
      assert(Date.now() - quoted < 3500, "an old price stayed on the page");
      // Signing in again from one test's window comes back to that test.
      await chart.unroute(/\/api\/game\?/); await chart.route(/\/api\/game\?/, route => route.fulfill({status: 401, json: {}}));
      await chart.route(/\/login\?/, route => route.fulfill({contentType: "text/html", body: "Sign in"}));
      await chart.goto(site + "/round?test=" + "1".repeat(24)); await chart.waitForURL(url => url.searchParams.get("next") === "/round?test=" + "1".repeat(24));
      await chart.close();
      notes.push("late and old prices");
      // The look stays after leaving.
      await page.click(".look button"); await page.waitForSelector("html[data-look=dark]"); await page.goto(site + "/compare"); await page.waitForSelector("html[data-look=dark]");
      await page.click(".look button"); await page.waitForSelector("html[data-look=light]");
      // Signed out means out.
      await page.goto(site + "/settings"); await page.click("form[action='/logout'] button"); await page.waitForURL(/\/login/);
      await page.goto(site + mine); await page.waitForURL(/\/login/);
      notes.push("sign out");
      console.log(engine, kind, "PASS\n  " + notes.join("\n  "));
    }
    assert.deepEqual([...new Set(errors)], [], "browser errors");
  } finally { await browser.close(); }
})().catch(error => { console.error(engine, part, kind, look, "FAIL", error.message); process.exit(1); });
