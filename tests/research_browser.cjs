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
    await page.goto("http://127.0.0.1:8107/#lab");
    assert.equal(calls, 0);
    await page.locator('a[href="#research"]').click();
    await page.getByText("Provisional", {exact:true}).waitFor();
    await page.getByText(/11 untied days/).waitFor();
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
    assert.deepEqual(errors, []);
    console.log("Research navigation, accessibility of text, safe rendering, stale data and widths passed");
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode = 1;});
