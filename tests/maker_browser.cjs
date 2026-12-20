/* Run on the VM in claude-pw-php:1.62.0, sharing the preview container's
 * network namespace. Mount the checkout read-only and a task output dir at /out.
 * Example command inside that container: node /work/tests/maker_browser.cjs
 * Screenshots and a compact JSON report contain synthetic observations only.
 */
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { chromium } = require("playwright");
const origin = "http://127.0.0.1:8107";
const report = {checks: [], layout: [], pageErrors: [], fixture: "synthetic maker observations"};
const zero = () => ({net: "0.00", fees: "0.00", filled: 0, partial: 0, wins: 0});
function fixture(phase = "settled", nowMs = Date.now()) {
  const now = new Date(nowMs).toISOString();
  if (phase === "offline") return {mode: "practice", state: "offline", as_of: null, rows: []};
  const rows = [
    {key: "settle", name: "Hold to the result", quantity: 7, signals: 3, compared: 2, pending: 1, excluded: 0,
      now: {net: "0.50", fees: "0.14", filled: 2, partial: 0, wins: 1},
      wait: {net: "0.70", fees: "0.00", filled: 1, partial: 1, wins: 1}, missed_wins: 0, avoided_losses: 1, delta: "0.20"},
    {key: "lower_settle", name: "Lower-price hold to the result", quantity: 3, signals: 3, compared: 2, pending: 0, excluded: 1,
      now: {net: "-0.50", fees: "0.05", filled: 2, partial: 0, wins: 1},
      wait: {net: "0.00", fees: "0.00", filled: 1, partial: 0, wins: 1}, missed_wins: 1, avoided_losses: 0, delta: "0.50"},
  ];
  for (const row of rows) row.latest = {
    ticker: "KXBTC15M-SYNTHETIC-15", side: row.key === "settle" ? "yes" : "no", at: now, state: "settled",
    now: {qty: String(row.quantity), fee: row.now.fees, net: row.now.net},
    wait: {qty: row.key === "settle" ? "2" : "3", fee: "0.00", net: row.wait.net},
    reason: row.key === "settle" ? "Synthetic partial fill: 2 of 7 contracts." : "Synthetic finished observation.",
  };
  if (phase === "waiting" || phase === "pending") {
    for (const row of rows) {
      Object.assign(row, {signals: phase === "pending" ? 1 : 0, compared: 0, pending: phase === "pending" ? 1 : 0,
        excluded: 0, now: zero(), wait: zero(), missed_wins: 0, avoided_losses: 0, delta: "0.00"});
      row.latest = phase === "waiting" ? null : {...row.latest, state: "settling",
        now: {qty: String(row.quantity), fee: "0.05", net: null},
        wait: {qty: "2", fee: "0.00", net: null}, reason: "Synthetic partial fill. Waiting for settlement."};
    }
  }
  const totals = {signals: 0, compared: 0, pending: 0, excluded: 0, now: zero(), wait: zero(), delta: "0.00", missed_wins: 0, avoided_losses: 0};
  for (const row of rows) {
    for (const key of ["signals", "compared", "pending", "excluded", "missed_wins", "avoided_losses"]) totals[key] += row[key];
    for (const arm of ["now", "wait"]) {
      for (const key of ["filled", "partial", "wins"]) totals[arm][key] += row[arm][key];
      for (const key of ["net", "fees"]) totals[arm][key] = (Number(totals[arm][key]) + Number(row[arm][key])).toFixed(2);
    }
    totals.delta = (Number(totals.delta) + Number(row.delta)).toFixed(2);
  }
  totals.rounds = totals.compared ? 2 : 0;
  totals.mean = totals.compared ? "0.175" : null;
  totals.exclusions = totals.excluded ? {"Missing price data": 1} : {};
  if (phase === "watching" || phase === "excluded") {
    rows[0].latest.state = phase;
    rows[0].latest.reason = phase === "watching" ? "Retrying after the displayed price changed." : "Missing price data.";
  }
  return {mode: "practice", as_of: phase === "stale" ? new Date(nowMs - 180000).toISOString() : now,
    started: "2026-12-20T17:00:00Z", state: phase === "waiting" ? "waiting" : phase === "offline" ? "offline" : "ready",
    ticker: "KXBTC15M-SYNTHETIC-15", rows, totals};
}

(async () => {
  await fs.mkdir("/out", {recursive: true});
  const browser = await chromium.launch({headless: true, args: ["--no-sandbox"]});
  let context;
  try {
    context = await browser.newContext({viewport: {width: 1440, height: 1000}, timezoneId: "America/Los_Angeles", locale: "en-US"});
    const page = await context.newPage();
    page.on("pageerror", error => report.pageErrors.push(error.message));
    await page.clock.install();
    let phase = "offline", requests = 0;
    await page.route("**/api/practice/maker", async route => {
      requests += 1;
      if (phase === "error") return route.fulfill({status: 503, contentType: "application/json", body: '{"error":"synthetic unavailable"}'});
      if (phase === "unauthorized") return route.fulfill({status: 401, contentType: "application/json", body: '{"error":"authentication_required"}'});
      const nowMs = await page.evaluate(() => Date.now());
      await route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify(fixture(phase, nowMs))});
    });
    const text = selector => page.locator(selector).textContent();
    const check = (label, condition) => { assert.ok(condition, label); report.checks.push(label); };
    async function waitText(selector, expected) {
      await page.waitForFunction(({selector, expected}) => document.querySelector(selector)?.textContent.includes(expected), {selector, expected}, {timeout: 10000});
    }
    async function update(next, selector, expected) {
      phase = next;
      const before = requests;
      await page.clock.fastForward(5100);
      await page.waitForFunction(() => !document.querySelector("#maker-test").hidden);
      // Wait for real network processing after advancing only the application timer.
      await waitText(selector, expected);
      check("Rendered " + next + " response", requests > before);
    }
    await page.goto(origin + "/#recipes", {waitUntil: "networkidle"});
    await page.clock.fastForward(11000);
    check("No maker polling on another practice tab", requests === 0);
    await page.locator('.page-nav a[href="#maker-test"]').click();
    await waitText("#maker-status", "Data unavailable");
    check("Offline startup has no fake zeroes or stale warning", await text("#maker-delta") === "Unknown" && await text("#maker-fees") === "Unknown");
    await update("waiting", "#maker-status", "Waiting for eligible signals");
    check("Zero comparisons do not imply a profit tie", await text("#maker-delta") === "Waiting" && await text("#maker-fees") === "Waiting");
    check("Two independent recipes rendered", await page.locator("[data-maker-recipe]").count() === 2);
    const details = page.locator('[data-maker-recipe="settle"] details');
    await details.locator("summary").click();
    await page.locator("#maker-method summary").click();
    const method = await text("#maker-method");
    for (const phrase of ["one signal per recipe per round", "original maximum price", "best bid", "250 milliseconds", "10 seconds from the signal", "final minute", "partial fills", "displayed order depth", "Missing data is excluded", "late round result", "37 practice accounts", "never place live orders", "not spendable cash"])
      check("Explanation includes " + phrase, method.includes(phrase));
    check("Fee difference distinguished from profit", (await text("#maker-test")).includes("not profit"));
    await update("pending", '[data-maker-recipe="settle"] [data-maker-field="latest"]', "Waiting for the round result");
    check("Pending settlement preserves pending net", (await details.textContent()).includes("net pending"));
    check("Pending partial quantity disclosed", (await details.textContent()).includes("2 contracts"));
    check("Details remain open after refresh", await details.getAttribute("open") !== null);
    check("Singular signal is grammatical", (await text('[data-maker-recipe="settle"]')).includes("1 signal ·"));
    await update("watching", '[data-maker-recipe="settle"] [data-maker-field="reason"]', "Retrying after the displayed price changed.");
    await update("excluded", '[data-maker-recipe="settle"] [data-maker-field="reason"]', "Missing price data.");
    await update("settled", '[data-maker-recipe="settle"] [data-maker-field="latest"]', "Round finished");
    check("Net difference remains the main metric", await text("#maker-delta") === "+$0.70");
    check("Fee comparison is separate", await text("#maker-fees") === "+$0.19");
    check("Fees include balance rounding", (await text("#maker-test")).includes("including balance rounding"));
    check("Distinct rounds and per-signal mean disclosed", (await text("#maker-sample")).includes("2 distinct finished rounds") && (await text("#maker-sample")).includes("+$0.18"));
    check("Small sample caution visible", (await text("#maker-sample")).includes("Small samples can be misleading"));
    check("Excluded reasons visible", (await text("#maker-exclusions")).includes("Missing price data (1)"));
    check("Fill count includes comparison denominator", (await text('[data-maker-recipe="settle"] [data-maker-field="wait-filled"]')).trim() === "1 / 2");
    check("Partial fills disclosed", (await text('[data-maker-recipe="settle"] [data-maker-field="wait-partial"]')).trim() === "1");
    check("Missed winners and avoided losses disclosed", (await text("#maker-outcomes")).includes("Missed winners 1 · Avoided losses 1"));
    check("Unknown exclusions disclosed", (await text("#maker-outcomes")).includes("1 excluded/unknown"));
    check("Friendly side labels", (await details.textContent()).includes("Up (YES)"));
    check("Pacific timestamp", /PST|PDT/.test(await text("#maker-updated")));
    await update("stale", "#maker-status", "90 seconds");
    check("Stale values retained visibly", await text("#maker-delta") === "+$0.70");
    await update("offline", "#maker-status", "Data unavailable");
    await update("error", "#maker-status", "Update unavailable");
    check("Network error retains last known values", await text("#maker-delta") === "+$0.70");
    await update("settled", "#maker-status", "Comparison up to date");

    // Deterministic page-visibility event: verifies the app's inactive-tab path,
    // rather than relying on headless Chromium's OS tab activation behavior.
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", {configurable: true, get: () => true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    const paused = requests;
    await page.clock.fastForward(16000);
    check("No polling while document is hidden (simulated visibility)", requests === paused);
    await page.evaluate(() => {
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitText("#maker-status", "Comparison up to date");
    check("Polling resumes on document visibility", requests > paused);
    await page.locator('.page-nav a[href="#recipes"]').click();
    await page.waitForFunction(() => document.querySelector("#maker-test").hidden);
    const away = requests;
    await page.clock.fastForward(16000);
    check("Polling stops after navigating away", requests === away);
    await page.locator('.page-nav a[href="#maker-test"]').click();
    await waitText("#maker-status", "Comparison up to date");
    check("Open details survive tab navigation", await details.getAttribute("open") !== null);
    await page.reload({waitUntil: "networkidle"});
    await waitText("#maker-delta", "+$0.70");
    check("Direct hash navigation loads maker results", await page.locator("#maker-test").isVisible());
    await page.locator('[data-maker-recipe="settle"] details summary').click();
    for (const width of [1440, 375, 320]) {
      await page.setViewportSize({width, height: width === 1440 ? 1000 : 900});
      const layout = await page.evaluate(() => {
        const panel = document.querySelector("#maker-test");
        return {width: innerWidth, pageWidth: document.documentElement.scrollWidth, panelWidth: panel.clientWidth, panelScroll: panel.scrollWidth};
      });
      report.layout.push(layout);
      if (width !== 320) await page.screenshot({path: "/out/maker-" + (width === 1440 ? "desktop" : "phone") + ".png", fullPage: true});
    }
    for (const layout of report.layout) {
      check("No page overflow at " + layout.width, layout.pageWidth <= layout.width + 1);
      check("No maker panel overflow at " + layout.width, layout.panelScroll <= layout.panelWidth + 1);
    }
    // Login fixture confirms the existing session-expiry navigation without credentials.
    await page.route("**/login", route => route.fulfill({status: 200, contentType: "text/html", body: "<!doctype html><title>Synthetic sign in</title><p>Sign in</p>"}));
    phase = "unauthorized";
    await page.clock.fastForward(5100);
    await page.waitForURL(origin + "/login");
    check("Expired session navigates to sign in", page.url() === origin + "/login");
    check("No uncaught browser errors", report.pageErrors.length === 0);
    report.passed = true;
    console.log(JSON.stringify(report, null, 2));
  } catch (error) {
    report.passed = false;
    report.error = error.stack || String(error);
    console.error(report.error);
    process.exitCode = 1;
  } finally {
    await fs.writeFile("/out/maker-browser-report.json", JSON.stringify(report, null, 2) + "\n");
    await context?.close();
    await browser.close();
  }
})();
