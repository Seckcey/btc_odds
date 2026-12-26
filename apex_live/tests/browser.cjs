// Run in the synthetic preview's network namespace only.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch({args:["--disable-dev-shm-usage"]});
  try {
    const page = await browser.newPage({viewport:{width:1366,height:980}});
    page.setDefaultTimeout(9000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", m => {if (m.type()==="error" && !m.text().includes("404")) errors.push(m.text())});
    await page.goto("http://127.0.0.1:14516/");
    await page.fill("[name=code]","fixture");
    await page.click("button");
    await page.locator("#round-price").filter({hasText:"97,150"}).waitFor();
    assert.equal(await page.locator(".slot").count(),4);
    const popup = page.waitForEvent("popup");
    await page.click("#round-pop");
    const tile = await popup;
    await tile.locator("#round-price").filter({hasText:"97,150"}).waitFor();
    assert.equal(await tile.locator(".slot").count(),0);
    await tile.close();
    // The selector lists every recipe of Paper by its name there. Most are sized by a share of the money.
    assert.equal(await page.locator("#slot-4 optgroup").count(),3);
    assert.equal(await page.locator("#slot-4 option").count(),33);
    const five = page.locator("#slot-4");
    await five.locator("select").selectOption({label:/^\$250 gap, 25% of money/.exec(await five.locator("option[value=gap250_pct25]").innerText()).input});
    assert.equal(await five.locator("[name=quantity]").inputValue(),"100");
    assert.equal(await five.locator(".size-label").innerText(),"Most contracts per buy");
    // A smaller limit stays when only the gap or the share changes. Another kind of recipe suggests its own size.
    await five.locator("[name=quantity]").fill("7");
    await five.locator("select").selectOption("gap300_pct25");
    assert.equal(await five.locator("[name=quantity]").inputValue(),"7");
    await five.locator("select").selectOption("no_stop");
    await five.locator("select").selectOption("gap250_pct25");
    assert.equal(await five.locator("[name=quantity]").inputValue(),"100");
    await five.locator("[name=budget]").fill("40");
    assert.match(await five.locator(".estimate").innerText(),/^Spends up to \$10\.00 with fees on the first purchase, and never more than 100 contracts\./);
    assert.match(await five.locator(".rule").innerText(),/5 minutes left.*at least \$250.*Up to 25%/);
    await five.locator("[name=budget]").fill("2");
    assert.match(await five.locator(".estimate").innerText(),/too little for one contract/);
    // A cheap leader that buys in steps says so when its small ones are too small.
    await five.locator("select").selectOption("build_up");
    await five.locator("[name=budget]").fill("100");
    assert.match(await five.locator(".estimate").innerText(),/^Spends up to \$3\.50 with fees on the first purchase, and never more than 100 contracts\. Its smallest purchases may be too little/);
    assert.match(await five.locator(".rule").innerText(),/two of the six reasons agree.*waits for the result/);
    await five.scrollIntoViewIfNeeded();
    await page.screenshot({path:"/out/five-setup.png"});
    await five.locator("select").selectOption("no_stop");
    assert.equal(await five.locator(".size-label").innerText(),"Contracts per buy");
    const first = page.locator("#slot-1");
    await first.locator("select").selectOption("settle");
    assert.equal(await first.locator("[name=quantity]").inputValue(),"100");
    await first.locator("[name=quantity]").fill("5");
    await first.locator("[name=budget]").fill("15");
    await page.waitForTimeout(5300);
    assert.equal(await first.locator("[name=budget]").inputValue(),"15");
    assert.equal(await first.locator("[name=quantity]").inputValue(),"5");
    await first.locator(".start").click();
    await first.locator(".on").waitFor();
    for (let i=2;i<=4;i++) {
      const slot = page.locator("#slot-"+i);
      await slot.locator("select").selectOption(["","", "build_up","gap250_pct25","no_stop"][i]);
      await slot.locator("[name=budget]").fill("25");
      await slot.locator("[name=quantity]").fill("10");
      await slot.locator(".start").click();
      await slot.locator(".on").waitFor();
    }
    assert.equal(await page.locator(".slot .on").count(),4);
    assert.match(await page.locator("#slot-3").innerText(),/\$250 gap, 25% of money[\s\S]*Up to 25% of its cash, at most 10 contracts/);
    assert.match(await page.locator("#slot-2").innerText(),/Build-up[\s\S]*Up to 3\.5% of its money per round, in up to 4 buys, at most 10 contracts per buy/);
    await page.locator("#slot-2 .stop").click();
    assert.equal(await page.locator(".slot .on").count(),3);
    await page.locator("#round-price").filter({hasText:"97,150"}).waitFor();
    await page.screenshot({path:"/out/desktop.png",fullPage:true});
    await page.setViewportSize({width:375,height:812});
    await page.screenshot({path:"/out/mobile.png",fullPage:true});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.locator("nav .stop").click();
    assert.equal(await page.locator(".slot .on").count(),0);
    assert.deepEqual(errors,[]);
    console.log("PASS: chart, popup, draft, four starts, independent and global stop, responsive width");
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
