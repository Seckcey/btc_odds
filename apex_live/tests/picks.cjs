// Run against the isolated preview with --picks. No production URLs or account access.
const { chromium, webkit } = require("playwright");
const assert = require("node:assert/strict");

(async () => {
  const engine = process.argv.includes("--webkit") ? webkit : chromium;
  const up = process.argv.includes("--up");
  const side = up ? "Up (YES)" : "Down (NO)";
  const need = up ? "at or above" : "below";
  const browser = await engine.launch();
  try {
    const page = await browser.newPage({viewport:{width:1366, height:980}});
    page.setDefaultTimeout(9000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    let mode = "normal";
    await page.route("**/api/current-round*", async route => {
      if (mode === "offline") return route.abort();
      const response = await route.fetch();
      const frame = await response.json();
      if (mode === "strict") frame.market.strike_type = "greater";
      if (mode === "unknown") delete frame.market.strike_type;
      if (mode === "missing") frame.market.target = null;
      if (mode === "next") {
        frame.market.ticker = "KXBTC15M-26DEC182130-30";
        frame.market.target = 98765;
      }
      if (mode === "ended") frame.now = frame.market.close + 1000;
      await route.fulfill({response, json:frame});
    });
    await page.goto("http://127.0.0.1:14516/");
    await page.fill("[name=code]", "fixture");
    await page.click("button");
    const pick = page.locator("#round-picks .pick").first();
    const rule = pick.locator(".pick-rule");
    await rule.filter({hasText:need + " $97,000.00"}).waitFor();
    assert.equal(await page.locator("#round-picks .pick").count(), 4);
    for (const [where, sent, confirmed] of [["#round-picks", "Order sent", "Confirmed"], ["#slot-1", "Order sent", "Confirmed"],
                                            ["#slot-2", "First order sent", "Last one confirmed"]]) {
      const shown = await page.locator(where).innerText();
      assert(shown.includes(side) && shown.includes(sent) && shown.includes(confirmed));
      assert(shown.includes("final 60-second average must be " + need));
    }
    assert.match(await pick.innerText(), /7 contracts held[\s\S]*91.5¢[\s\S]*\$6.44/);
    assert.match(await page.locator("#slot-2 .pick").innerText(), /3 contracts held[\s\S]*Bought 3 in 2 buys at 88¢[\s\S]*up to 4 times/);
    assert.match(await page.locator("#slot-3 .pick").innerText(), /No purchase confirmed/);
    assert.match(await page.locator('#round-picks .pick[data-slot="4"]').innerText(), /No open trade/);
    assert.equal(await page.locator("#slot-4 .pick").count(), 0);
    assert.match(await page.locator("#slot-4 .state").innerText(), /Waiting[\s\S]*No purchase yet/);
    assert.equal(await page.locator("#round-picks .pick-rule").count(), 2);
    const opened = page.waitForEvent("popup");
    await page.click("#round-pop");
    const popup = await opened;
    popup.on("pageerror", e => errors.push(e.message));
    await popup.locator("#picks-sync").filter({hasText:"Positions updated"}).waitFor();
    await popup.locator(".pick-rule").first().filter({hasText:need}).waitFor();
    assert.equal(await popup.locator("form").count(), 0);
    await popup.waitForResponse(r => r.url().includes("/round?update=1"));
    await popup.screenshot({path:"/out/popup.png", fullPage:true});
    await popup.close();
    await page.bringToFront();
    await page.locator("#picks-sync").filter({hasText:"Positions updated"}).waitFor();
    await page.screenshot({path:"/out/picks.png"});
    // Slot 3 waits for an order, so nobody can say how much is left. A slot with a trade can't be set to zero.
    assert.match(await page.locator("#left").innerText(), /still being confirmed/);
    assert(!/\$/.test(await page.locator("#left").innerText()));
    await page.locator("#slot-1").getByRole("button", {name:"Set results to zero"}).click();
    await page.locator("[role=alert]").filter({hasText:"Wait until this trade is finished. Then set the results to zero."}).waitFor();
    await page.setViewportSize({width:375, height:812});
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.locator("#round-tile").screenshot({path:"/out/picks-phone.png"});
    mode = "strict";
    await rule.filter({hasText:up ? "must be above" : "must be at or below"}).waitFor();
    for (const test of ["missing", "unknown"]) {
      mode = test;
      await rule.filter({hasText:"Waiting for Kalshi’s price"}).waitFor();
      mode = "normal";
      await rule.filter({hasText:need + " $97,000.00"}).waitFor();
    }
    mode = "next";
    await rule.filter({hasText:"different round"}).waitFor();
    assert(!(await page.locator("#slot-1 .pick").innerText()).includes("98,765"));
    mode = "offline";
    await rule.filter({hasText:"Waiting for the round"}).waitFor();
    mode = "ended";
    await rule.filter({hasText:"round ended"}).waitFor();
    // A response begun before hiding the tab must not mark old positions as fresh.
    await page.evaluate(async () => {
      const get = window.fetch;
      while (pending) await new Promise(resolve => setTimeout(resolve, 25));
      let resume;
      const gate = new Promise(resolve => { resume = resolve; });
      window.fetch = async (url, options) => {
        const answer = await get(url, options);
        if (url === "/?update=1") await gate;
        return answer;
      };
      const oldRefresh = refresh();
      Object.defineProperty(document, "hidden", {value:true, configurable:true});
      document.dispatchEvent(new Event("visibilitychange"));
      resume();
      await oldRefresh;
      if (!document.body.classList.contains("picks-stale")) throw Error("Old response marked fresh");
      window.fetch = get;
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await page.locator("body:not(.picks-stale)").waitFor();
    await page.route("**/?update=1", route => route.abort());
    await page.locator(".picks-stale").waitFor();
    assert(!await rule.isVisible());
    assert.deepEqual(errors, []);
    console.log("PASS", engine.name(), side, "slots, tile, popup, mobile, ties, missing data, rollover, failed refresh");
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
