/* Synthetic lab_preview.py on isolated loopback. Every favorites reply is made up here. */
const {chromium, webkit} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await ({chromium, webkit}[process.argv[2] || "chromium"]).launch();
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 900}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    const now = () => new Date().toISOString();
    const combos = [150, 250, 300].flatMap(gap => (gap === 150 ? [5, 10] : [5, 10, 25, 50, 100]).map(percent => ({gap, percent})));
    const row = ({gap, percent}, changes = {}) => ({
      key: `gap${gap}_pct${percent}`, name: `$${gap} gap · ${percent}% of available cash`, gap, percent, start: "100.0000",
      balance: "100.0000", available: "100.0000", at_risk: "0.0000", net: "0.0000", roi_percent: 0, settled: 0, wins: 0, losses: 0,
      win_rate_percent: null, average_win: null, average_loss: null, largest_loss: null, max_drawdown: "0.0000",
      max_drawdown_percent: 0, fees: "0.0000", qualified: 0, entered: 0, open: 0, partial: 0, missed: 0, missed_reasons: {},
      budget_too_small: 0, bankrupt: false, bankrupt_since: null, status: "active", ...changes});
    const history = combos.map(c => row(c));
    const set = (list, key, changes) => Object.assign(list.find(r => r.key === key), changes);
    // As text, "9.5000" sorts above "12.0000". The page must compare them as numbers.
    set(history, "gap250_pct25", {net: "12.0000", roi_percent: 12, balance: "112.0000", settled: 40, wins: 38, losses: 2, win_rate_percent: 95, average_loss: "-8.0000", largest_loss: "-9.0000", max_drawdown_percent: 9, qualified: 44, entered: 40, missed: 4, missed_reasons: {book_gap: 3, no_fill: 1}});
    set(history, "gap150_pct5", {net: "9.5000", roi_percent: 9.5, balance: "109.5000", settled: 60, wins: 58, losses: 2, win_rate_percent: 96.67, average_loss: "-2.0000"});
    set(history, "gap300_pct100", {net: "-99.4000", roi_percent: -99.4, balance: "0.6000", available: "0.6000", settled: 8, wins: 7, losses: 1, win_rate_percent: 87.5, average_loss: "-120.0000", missed: 2, qualified: 10, missed_reasons: {budget_too_small: 2}, budget_too_small: 2, status: "budget_too_small"});
    set(history, "gap250_pct100", {net: "-100.0000", roi_percent: -100, balance: "0.0000", available: "0.0000", settled: 3, losses: 3, status: "bankrupt", bankrupt: true, bankrupt_since: "2026-12-20T03:15:05.000000Z", name: "$250 gap · <img src=x>"});
    const experiment = (mode, recipes, changes = {}) => ({
      mode, online: true, state: "Watching the current game", at: now(), computed_at: "2026-12-21T01:00:00.000000Z",
      boundary: "2026-12-21T00:00:00.000000Z", recipes, coverage: {first: "2026-12-01T00:00:00.000000Z", last: "2026-12-20T23:45:00.000000Z",
        expected: 200, missing: 20, games: 180, evaluated: 150, unpriced: 10, excluded: 20, unpriced_reasons: {book_gap: 10}, excluded_reasons: {brti: 15, strike: 5}}, ...changes});
    const reply = {mode: "paper", minimum: 30, protocol: {}, recipes: [],
      reasons: {book_gap: "A break in the order book feed", budget_too_small: "The budget could not pay for one contract", no_fill: "The displayed offers were gone when the order arrived",
        brti: "No fresh BRTI price known at the cutoff", strike: "Price to beat not on record before the cutoff"},
      history: experiment("history", history), forward: experiment("forward", combos.map(c => row(c)),
        {coverage: {first: null, last: null, expected: 0, missing: 0, games: 0, evaluated: 0, unpriced: 0, excluded: 0, unpriced_reasons: {}, excluded_reasons: {}}})};
    const game = {ticker: "KXBTC15M-TEST-00", opened: "2026-12-20T10:00:00Z", closed: "2026-12-20T10:15:00Z", state: "settled", reason: null, side: "yes", budget: "25.0000",
      limit_price: "0.80", requested: "30", quantity: "30", cost: "24.3360", fees: "0.3360", payout: "30", settled: "2026-12-20T10:15:05Z", net: "5.6640", price: "100250", strike: "100000", gap: "250", fills: []};
    let calls = 0, details = [], failing = false, packs = 0;
    await page.route("**/api/practice/favorites**", r => {
      const path = new URL(r.request().url()).pathname.replace("/api/practice/favorites", "");
      assert.equal(r.request().method(), "GET");
      if (path === "/evidence") { ++packs; return r.fulfill({contentType: "text/plain", body: "PACK for review"}); }
      if (failing) return r.fulfill({status: 503, json: {error: "no"}});
      if (path) {
        details.push(path);
        return r.fulfill({json: {mode: "history", key: "k", name: "n", start: "100.0000", total: 44, curve: [["2026-12-20T10:15:05Z", "105.6640"], ["2026-12-20T11:15:05Z", "112.0000"]],
          rows: [{...game, state: "missed", reason: "book_gap", side: "no", gap: "-250", budget: null, limit_price: null, requested: null, quantity: null, cost: null, fees: null, payout: null, net: null}, game]}});
      }
      ++calls;
      for (const report of [reply.history, reply.forward]) if (report) report.at = now();
      return r.fulfill({json: reply});
    });
    await page.addInitScript(() => {
      Object.defineProperty(navigator, "clipboard", {configurable: true, value: {writeText: async text => {
        if (window.refuseCopy) throw new Error("refused");
        window.copied = text;
      }}});
    });
    const wake = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    const root = page.locator("#favorites"), compare = root.locator("#favorites-table .lab-table").nth(1);
    const names = () => compare.locator("tbody tr").evaluateAll(all => all.map(r => r.dataset.key));

    await page.goto("http://127.0.0.1:8107/#lab");
    assert.equal(calls, 0);
    await page.locator('.page-nav a[href="#favorites"]').click();
    await root.getByRole("heading", {name: "Five-Minute Favorites"}).waitFor();
    await compare.waitFor();
    assert.equal(await page.locator("#research").isVisible(), false);

    // The experiments stay apart, and the empty one says so.
    const past = root.locator('[data-experiment="history"]'), live = root.locator('[data-experiment="forward"]');
    assert.match(await past.textContent(), /Ahead so far · \$250 gap · 25% of available cash · \+\$12\.00 \(12\.00%\) after 40 games/);
    assert.match(await past.textContent(), /150 games judged of 200 quarter hours/);
    assert.match(await live.textContent(), /No qualifying game has settled yet/);
    assert.match(await root.locator("#favorites-both").textContent(), /None yet/);
    assert.equal(await root.locator('[data-mode="history"]').getAttribute("aria-pressed"), "true");

    // Sorting compares numbers. Unknown figures stay last both ways.
    assert.equal((await names()).length, 12);
    assert.deepEqual((await names()).slice(0, 2), ["gap250_pct25", "gap150_pct5"]);
    assert.equal((await names()).at(-1), "gap250_pct100");
    await compare.getByRole("button", {name: /^Net profit/}).focus();
    await page.keyboard.press("Enter");
    assert.deepEqual((await names()).slice(0, 2), ["gap250_pct100", "gap300_pct100"]);
    assert.equal(await compare.locator('th[aria-sort="ascending"]').count(), 1);
    assert.equal(await page.evaluate(() => document.activeElement.id), "favorites-by-net");
    await compare.getByRole("button", {name: "Average loss"}).click();
    assert.deepEqual((await names()).slice(0, 3), ["gap150_pct5", "gap250_pct25", "gap300_pct100"]);
    await compare.getByRole("button", {name: /^Average loss/}).click();
    assert.deepEqual((await names()).slice(0, 3), ["gap300_pct100", "gap250_pct25", "gap150_pct5"]);
    await root.getByLabel("Sort by").selectOption("settled");
    assert.equal((await names())[0], "gap150_pct5");
    // Every figure has its own column.
    assert.equal(await compare.locator("thead th").count(), 25);

    // Too small a budget and bankruptcy are different states.
    assert.match(await compare.locator('[data-key="gap300_pct100"]').textContent(), /Budget too small/);
    assert.match(await compare.locator('[data-key="gap250_pct100"]').textContent(), /Bankrupt/);
    assert.match(await compare.locator('[data-key="gap300_pct100"]').textContent(), /Too few settled games to rank/);

    // Coverage explains what was lost.
    const cover = root.locator("#favorites-coverage");
    assert.match(await cover.textContent(), /75\.00% of quarter hours/);
    assert.match(await cover.textContent(), /No fresh BRTI price known at the cutoff · 15 games/);

    // One combination, from the keyboard.
    await compare.locator("#favorites-open-gap250_pct25").focus();
    await page.keyboard.press("Enter");
    const detail = root.locator("#favorites-detail");
    await detail.getByRole("img", {name: /Balance after each settled game, from \$100\.00 to \$112\.00/}).waitFor();
    assert.deepEqual(details, ["/history/gap250_pct25"]);
    assert.match(await detail.textContent(), /A break in the order book feed \(3\)/);
    assert.match(await detail.locator("tbody tr").first().textContent(), /Down.*Missed · A break in the order book feed/);
    assert.match(await detail.locator("tbody tr").nth(1).textContent(), /Up.*80¢.*Won.*\+\$5\.66/);

    // An unchanged report keeps focus and does not fetch the games again.
    await wake();
    await page.waitForTimeout(200);
    assert.equal(details.length, 1);
    assert.equal(await page.evaluate(() => document.activeElement.id), "favorites-open-gap250_pct25");

    // The other experiment has its own figures and its own games.
    await root.locator('[data-mode="forward"]').click();
    await detail.getByRole("heading", {name: /Forward test/}).waitFor();
    await detail.getByRole("img").waitFor();
    assert.equal(details.at(-1), "/forward/gap250_pct25");
    assert.match(await cover.textContent(), /No game has been counted yet/);
    await root.locator('[data-mode="history"]').click();

    // A combination that is ahead in both appears once each side has enough games.
    set(reply.forward.recipes, "gap250_pct25", {net: "3.0000", roi_percent: 3, settled: 31});
    reply.forward.computed_at = now();
    await wake();
    await root.locator("#favorites-both li").waitFor();
    assert.match(await root.locator("#favorites-both").textContent(), /forward \+\$3\.00 over 31 games · history \+\$12\.00 over 40 games/);

    // Rules open from the keyboard.
    await root.getByText("What do the words mean?").focus();
    await page.keyboard.press("Enter");
    await root.getByText(/A balance under \$1 is not bankrupt/).waitFor();

    // The evidence pack is fetched only when asked for, and it can always be copied by hand.
    assert.equal(packs, 0);
    await root.getByRole("button", {name: "Copy evidence pack"}).click();
    await root.getByText(/Nothing was sent/).waitFor();
    assert.equal(await page.evaluate(() => window.copied), "PACK for review");
    await page.evaluate(() => { window.refuseCopy = true; });
    await root.getByRole("button", {name: "Copy evidence pack"}).click();
    await root.getByText(/text is ready below/).waitFor();
    assert.equal(await root.locator("#favorites-text").inputValue(), "PACK for review");

    for (const width of [1440, 921, 760, 390, 320]) {
      await page.setViewportSize({width, height: 840});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), "page too wide at " + width);
    }
    // A phone hides the column headings, so the sort control stays reachable.
    assert.equal(await root.getByLabel("Sort by").isVisible(), true);

    // Old and failed reports are never shown as current.
    reply.history.online = reply.forward.online = false;
    await wake();
    await root.getByText(/The paper service has stopped reporting\. The last figures are shown/).waitFor();
    failing = true;
    await wake();
    await root.getByText(/could not be loaded.*may be out of date/).waitFor();
    assert.equal((await names()).length, 12);
    failing = false;
    reply.history = reply.forward = null;
    await wake();
    await root.getByText(/Nothing needs to be switched on/).waitFor();
    assert.equal(await root.locator("img, script").count(), 0);
    assert.deepEqual(errors, []);
    console.log("Favorites experiments, numeric sorting, statuses, coverage, detail, evidence, stale data and widths passed");
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
