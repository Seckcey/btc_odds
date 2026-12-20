// Only run inside the simulated desk's isolated network namespace.
const {chromium,webkit} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const engine = process.argv.includes("--webkit") ? webkit : chromium;
const variant = engine.name();
const set = (name,value) => fs.writeFileSync("/scenarios/" + name, value);

(async () => {
  const browser = await engine.launch();
  const errors = [];
  try {
    const page = await browser.newPage({viewport:{width:1366,height:990}});
    page.setDefaultTimeout(13000);
    page.on("pageerror", e => errors.push(e.message));
    const before = [];
    page.on("request", req => {
      const url = new URL(req.url());
      if (url.origin !== "http://127.0.0.1:14516") errors.push("unexpected origin");
      if (req.method() === "POST") before.push(url.pathname);
    });
    await page.goto("http://127.0.0.1:14516/");
    await page.fill("[name=code]","fixture");
    await page.click("button");
    if (process.argv.includes("--buy-pending")) {
      await page.locator("#aw-issues").filter({hasText:"Slot 2 is waiting"}).waitFor();
      assert.match(await page.locator("#aw-trades").innerText(),/1 open · 1 pending .*reserved/);
      await page.click('[data-ask*="picks"]');
      await page.locator("#aw-log").filter({hasText:"No purchase is confirmed"}).waitFor();
      assert.deepEqual(errors,[]);
      console.log("PASS pending purchase has reserved cash and is not marked as filled");
      return;
    }
    await page.locator('#astra[data-state="ok"]').waitFor();
    if (process.argv.includes("--rollover")) {
      await page.locator("#aw-opening").filter({hasText:"$98.42"}).waitFor();
      await page.locator("#aw-opening").filter({hasText:"$99.35"}).waitFor({timeout:75000});
      assert.equal(await page.locator("#aw-change").textContent(),"+$0.93");
      await page.click("#aw-compare");
      await page.locator("#aw-rows").filter({hasText:"+$0.93"}).waitFor();
      await page.click('[data-ask*="last round"]');
      await page.locator("#aw-log").filter({hasText:"gained $0.93"}).waitFor();
      assert.deepEqual(errors,[]);
      console.log("PASS two recipes settled once, new opening balance and chat after round change");
      return;
    }
    assert.equal(await page.locator(".setup, .stop, .start").count(), 0);
    const find = (id, value) => page.locator("#aw-"+id).filter({hasText:value}).waitFor();
    const message = async (q, expected) => {
      const old = await page.locator(".aw-reply").last().elementHandle();
      await page.fill("#aw-question",q);
      await page.press("#aw-question","Enter");
      await page.waitForFunction(previous => {
        const messages = document.querySelectorAll(".aw-reply");
        return messages.length > 0 && messages[messages.length - 1] !== previous;
      }, old);
      await old.dispose();
      await page.locator(".aw-reply").last().filter({hasText:expected}).waitFor();
    };
    await find("cash","$89.35");
    await find("risk","$9.07");
    await find("net","-$1.58");
    await find("previous","$98.42");
    await find("opening","$98.42");
    await find("change","+$0.56");
    await find("note","same side");
    await page.click('[data-ask*="after fees"]');
    await find("log","Wins earned $1.65 and losses cost $3.23");
    const tile = page.locator("#astra");
    await tile.screenshot({path:"/out/"+variant+"-watch.png"});
    await page.screenshot({path:"/out/"+variant+"-desk.png",fullPage:true});
    await message("And slot 2?", "Slot 2 won 1 of 2");
    await message("What does slot 1 need to win?", "at or above $97,000.00");
    await message("What about slot 2?", "Slot 2 holds 4 Up");
    await message("What happened last round?", "gained $0.56");
    await message("And slot 1?", "This round began with $61.09");
    await page.click("#aw-compare");
    await find("rows","Round gain / loss");
    const field = label => page.locator("#aw-rows tr").filter({has:page.getByRole("rowheader",{name:label,exact:true})});
    const cells = label => field(label).locator("td").allTextContents();
    assert.deepEqual(await cells("Started with"),["$97.86","$98.42","+$0.56"]);
    assert.deepEqual(await cells("Ended with"),["$98.42","—","—"]);
    assert.deepEqual(await cells("Round gain / loss"),["+$0.56","—","—"]);
    assert.deepEqual(await cells("Before fees"),["+$0.60","—","—"]);
    await page.locator("#aw-rounds").screenshot({path:"/out/"+variant+"-comparison.png"});
    await page.selectOption("#aw-scope","1");
    await find("rows","Average buy");
    assert.deepEqual(await cells("Contracts held"),["0","6","+6"]);
    await page.selectOption("#aw-scope","market");
    await find("rows","Bitcoin price");
    assert.deepEqual(await cells("Price to beat"),["$96,965.00","$97,000.00","+$35.00"]);
    await page.selectOption("#aw-scope","desk");
    await find("rows","Round fees");
    await page.selectOption("#aw-end",{index:1});
    await find("which","Selected");
    assert.deepEqual(await cells("Round gain / loss"),["+$0.64","+$0.56","−$0.08"]);
    await page.selectOption("#aw-end",{index:3});
    await find("window","No trades");
    assert.deepEqual(await cells("Round gain / loss"),["−$3.23","$0.00","+$3.23"]);
    await page.selectOption("#aw-end","0");
    await find("which","Current");
    await page.click("#aw-compare");
    await message("Sell everything", "can’t trade");
    await message("<b>What is my balance?</b>","$89.35 free");
    assert.equal(await page.locator("#aw-log b").count(),0);
    await page.click("#aw-clear");
    assert.equal(await page.locator(".aw-question").count(),0);
    await page.setViewportSize({width:375,height:812});
    await page.click('[data-ask*="cash"]');
    await find("log","$9.07 at risk");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await tile.screenshot({path:"/out/"+variant+"-phone.png"});
    await page.click("#aw-compare");
    await find("rows","Account cash");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.locator("#aw-rounds").screenshot({path:"/out/"+variant+"-mobile-comparison.png"});
    if (engine === chromium) {
      set("desk","pending");
      await find("issues","Slot 2 is waiting");
      await page.locator("#aw-alerts summary").click();
      const latest = page.locator("#aw-events li").first();
      await latest.filter({hasText:"Slot 2 is waiting"}).waitFor();
      const initialNotices = await page.locator("#aw-events li").allTextContents();
      await page.waitForTimeout(4700);
      // Older resolved incidents can have the same text. No new event during this incident.
      assert.deepEqual(await page.locator("#aw-events li").allTextContents(), initialNotices);
      assert(!initialNotices[1]?.includes("waiting for order"));
      set("chat","exhausted");
      await message("Explain my fees", "credit allowance");
      set("chat","unavailable");
      await message("How much cash?", "Ask Astra is unavailable");
      assert.match(await page.locator("#aw-issues").innerText(), /Slot 2 is waiting/);
      set("chat","");
      set("desk","stale");
      await find("issues","No fresh desk update");
      await find("cash","—");
      await find("opening","—");
      assert.equal(await page.locator("#aw-rows tr").count(),0);
      await message("What did my recipes choose?", "fresh desk update");
      set("desk","");
      await find("health","Checks passed");
      await find("cash","$89.35");
      await page.route("**/api/astra/watch",route => route.abort());
      await find("health","Watch offline");
      await find("net","—");
      await page.unroute("**/api/astra/watch");
      await find("health","Checks passed");
      await page.context().clearCookies();
      await page.waitForURL("**/signin");
    }
    assert(before.every(path => ["/signin","/api/astra/ask"].includes(path)));
    assert.deepEqual(errors,[]);
    console.log("PASS",variant,"isolated watch, free text, follow-up, no actions, responsive and no external requests");
  } finally {
    set("desk","");
    set("chat","");
    await browser.close();
  }
})().catch(e=>{console.error(e);process.exitCode=1});
