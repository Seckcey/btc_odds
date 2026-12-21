/* Synthetic lab_preview.py on isolated loopback. */
const {chromium, webkit} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await ({chromium, webkit}[process.argv[2] || "chromium"]).launch();
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    const arm = {observed:3, net: "0.09", trades: 1, fees: ".01", counts: {}, actions: [], available: "80.09", idle: 20, equity: "100.09"};
    const data = {
      at: new Date().toISOString(), state: "Processing", quality: {count:96, clean:40, shared:52, delayed:9, reasons:{"quiet gap":2}},
      research: {id:1, day:[5,3], phase:"forward", count:5, target:1344, backlog:2, usable:3, processed:5,
        trials:255, families:23, folds:[], excluded:{gap:2}, peak:{}, completed:[], names:{settle:"Wait <img>"},
        plan:{slots:[["settle",7]], allocation:80, cap:7}, forward_results: {min_untied:11, target:1344, verdict:"Provisional", clean:3, rounds:5,
          arms:{"100":arm,benchmark:arm,stress:arm,deposit:arm,shortage:arm}, regimes:{}, delta:0}}
    };
    let calls = 0;
    await page.route("**/api/practice/research", r => {
      assert.equal(r.request().method(), "GET");
      ++calls;
      return r.fulfill({json:data});
    });
    // Fourteen failed rounds, newest first.
    const opened = Date.UTC(2026, 11, 19, 12);
    const reader = (name, issues, pause) => ({reader:name, issues, pause, samples:200, gaps:issues.includes("gap") ? 2 : 0, delayed:1, reconnects:0});
    const rounds = Array.from({length:14}, (_, i) => ({
      open:new Date(opened - i * 9e5).toISOString(), close:new Date(opened - i * 9e5 + 9e5).toISOString(),
      market:true, cause:"other_pause", first_book:.4, readers:[reader("quiet", ["pause"], 12.345), reader("trials", ["pause"], 7)]
    }));
    Object.assign(rounds[0], {cause:"late_first_book", first_book:5, readers:[reader("quiet", ["pause"], 5), reader("trials", ["pause"], 5)]});
    Object.assign(rounds[1], {cause:null, first_book:null, readers:[reader("quiet", ["gap"], 4.999), reader("<img src=x>", [], 1)]});
    Object.assign(rounds[2], {market:false, cause:null, first_book:null});
    Object.assign(rounds[3], {cause:null, first_book:null, readers:[reader("quiet", ["missing"], null), reader("trials", [], 1)]});
    Object.assign(rounds[5], {cause:"other_unmeasured", first_book:null, readers:[reader("quiet", ["pause"], 6), reader("trials", ["missing"], null)]});
    let failureCalls = 0, change = {}, failing = false, held = null;
    await page.route("**/api/practice/research/rounds", async r => {
      assert.equal(r.request().method(), "GET");
      ++failureCalls;
      if (held) await held;
      if (failing) return r.fulfill({status:503, json:{}});
      return r.fulfill({json:{state:"ready", stale:false, age:20, awaiting:false, missing:[], at:new Date().toISOString(),
        start:rounds[13].open, end:rounds[0].close, count:96, clean:82, failed:14, limit:5, rounds, ...change}});
    });
    // Move only the page's wall clock, as when a tab wakes hours later. Its timers do not run in between.
    await page.addInitScript(() => {
      const now = Date.now.bind(Date);
      window.ahead = 0;
      Date.now = () => now() + window.ahead;
    });
    const wake = ms => page.evaluate(by => {
      window.ahead += by;
      document.dispatchEvent(new Event("visibilitychange"));
    }, ms);
    await page.goto("http://127.0.0.1:8107/#lab");
    assert.equal(calls, 0);
    assert.equal(failureCalls, 0);
    await page.locator('a[href="#research"]').click();
    await page.getByText("Provisional", {exact:true}).waitFor();
    await page.getByText(/11 untied days/).waitFor();
    await page.getByText(/14 of 96 closed rounds failed/).waitFor();
    const items = page.locator("#research .feed-rounds li");
    assert.equal(await items.count(), 14);
    assert.equal(await items.first().locator("time").getAttribute("datetime"), rounds[0].open);
    assert.match(await items.nth(0).textContent(), /Late first book\. The first saved update came 5\.00 s.*Main reader failed · longest pause 5\.00 s, limit is under 5 s/);
    assert.match(await items.nth(1).textContent(), /longest pause 4\.99 s · 2 breaks in the book/);
    assert.match(await items.nth(2).textContent(), /No single matching market/);
    assert.match(await items.nth(3).textContent(), /no complete record for this round/);
    assert.match(await items.nth(4).textContent(), /The first book was not late.*12\.34 s/);
    assert.match(await items.nth(5).textContent(), /The other has no full measurement, so its pauses are unknown/);
    // The older rounds open from the keyboard.
    assert.equal(await items.nth(12).isVisible(), false);
    await page.getByText("Show 2 older failed rounds").focus();
    await page.keyboard.press("Enter");
    await items.nth(12).waitFor();
    assert.equal(await page.locator("#research img, #research button, #research input").count(), 0);
    assert.equal(await page.locator("#research table tbody tr").count(), 5);
    assert.equal(await page.locator("#lab").isVisible(), false);
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({width, height:840});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
    }
    data.at = "2020-01-01T00:00:00Z";
    await page.locator('a[href="#lab"]').first().click();
    await page.locator('a[href="#research"]').click();
    await page.getByText(/Stale report/).waitFor();
    // Coming back within a minute reuses the list and keeps the older rounds open.
    assert.equal(failureCalls, 1);
    assert.equal(await items.nth(12).isVisible(), true);
    // A tab that wakes hours later marks its old list before the new one arrives.
    const old = page.getByText(/This check is out of date/), waiting = page.getByText(/round that just closed will appear here/);
    let release;
    held = new Promise(done => { release = done; });
    change = {awaiting:true};
    await wake(3 * 3600e3);
    await old.waitFor();
    assert.equal(await items.count(), 14);
    release();
    held = null;
    await waiting.waitFor();
    assert.equal(await old.count(), 0);
    assert.equal(failureCalls, 2);
    // It asks again sooner while a round is still being recorded.
    change = {stale:true, age:400};
    await wake(26e3);
    await old.waitFor();
    assert.equal(await waiting.count(), 0);
    assert.equal(failureCalls, 3);
    // A missing summary replaces the list instead of leaving it looking current.
    change = {state:"unavailable", missing:["trials"], rounds:undefined};
    await wake(56e3);
    await page.getByText("Not available yet · trial reader’s records. Retrying automatically.").waitFor();
    assert.equal(await items.count(), 0);
    failing = true;
    await wake(56e3);
    await page.getByText(/The round summary is not available right now/).waitFor();
    failing = false;
    change = {};
    await wake(0);
    await page.getByText(/14 of 96 closed rounds failed/).waitFor();
    assert.equal(await page.locator("#research img").count(), 0);
    assert.deepEqual(errors, []);
    console.log("Research navigation, accessibility of text, safe rendering, stale data and widths passed");
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode = 1;});
