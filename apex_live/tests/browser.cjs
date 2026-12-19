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
    const first = page.locator("#slot-1");
    await first.locator("select").selectOption("size_5");
    assert.equal(await first.locator("[name=quantity]").inputValue(),"5");
    await first.locator("[name=budget]").fill("15");
    await page.waitForTimeout(5300);
    assert.equal(await first.locator("[name=budget]").inputValue(),"15");
    await first.locator(".start").click();
    await first.locator(".on").waitFor();
    for (let i=2;i<=4;i++) {
      const slot = page.locator("#slot-"+i);
      await slot.locator("select").selectOption(["","", "hold","lower_3","no_stop"][i]);
      await slot.locator("[name=budget]").fill("25");
      await slot.locator("[name=quantity]").fill("10");
      await slot.locator(".start").click();
      await slot.locator(".on").waitFor();
    }
    assert.equal(await page.locator(".slot .on").count(),4);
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
