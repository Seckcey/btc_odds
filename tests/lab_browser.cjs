/* Synthetic lab_preview.py only. Both test containers share an isolated loopback. */
const {chromium, webkit} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const kind = process.argv[2] || "chromium";
  const browser = await ({chromium,webkit}[kind]).launch({args:kind === "chromium" ? ["--no-sandbox"] : []});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:920}});
    const errors = [];
    page.on("pageerror",e=>errors.push(e.message));
    page.on("console",m=>{ if(m.type()==="error" && !m.text().includes("Failed to load resource")) console.log(m.text().slice(0,200)); });
    page.setDefaultTimeout(8500);
    const q = id => page.locator("#lab-" + id);
    await page.goto("http://127.0.0.1:8107/#lab");
    await q("new").click();
    await q("budget").fill("80.01");
    assert.equal(await q("challenger").locator('option[value=settle]').count(),0);
    assert.equal(await q("base").locator('option[value=hundred]').count(),0);
    await q("number").selectOption("4");
    await q("split").click();
    assert.equal(await q("cash1").inputValue(),"20.01");
    await q("cash2").fill("25");
    assert(await q("submit").isDisabled());
    await q("split").press("Enter");
    await q("cap").fill("9");
    await q("count4").fill("3");
    for (const width of [320,768,1024,1440]) {
      await page.setViewportSize({width,height:900});
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"form overflow "+width);
    }
    await q("submit").click();
    await q("table").locator("tbody tr").first().waitFor();
    assert.equal(await q("table").locator("tbody tr").count(),37);
    await q("sort").selectOption("day");
    await q("filter").selectOption("ready");
    assert.equal(await q("table").locator("tbody tr").count(),35);
    await q("filter").selectOption("one");
    assert(await q("table").locator("tbody tr").count()<35);
    await q("filter").selectOption("");
    for (const width of [320,390,768,1024,1440]) {
      await page.setViewportSize({width,height:900});
      const overflow = await page.evaluate(()=>document.documentElement.scrollWidth > innerWidth ?
        [innerWidth, document.documentElement.scrollWidth, ...Array.from(document.querySelectorAll("body *"))
          .filter(e=>e.getBoundingClientRect().right>innerWidth).slice(0,10)
          .map(e=>[e.id||e.tagName,e.className,Math.round(e.getBoundingClientRect().right)])] : []);
      if (overflow.length) console.log("overflow", JSON.stringify(overflow));
      assert(!overflow.length,"table overflow "+width);
      if ([390,1440].includes(width)) await page.screenshot({path:"/out/"+kind+"-"+width+".png"});
    }
    await q("table").locator("button").first().click();
    assert.equal(await page.evaluate(()=>document.activeElement.id),"lab-detail");
    for (const pane of ["desk","pair","real"]) {
      await page.locator('[data-pane="'+pane+'"]').click();
      assert(await q(pane).isVisible());
    }
    await q("side").selectOption("yes");
    assert.equal(await q("fees").getAttribute("min"),"0");
    await q("qty").fill("2");
    await q("price").fill("91");
    await q("fees").fill("0.02");
    await q("net").fill("0.17");
    await q("verified").check();
    await q("actual").locator("[type=submit]").click();
    assert((await q("diff").textContent()).includes("-$0.02"));
    await page.locator('[data-pane="pair"]').click();
    await q("left").selectOption("goal_3");
    await page.waitForFunction(()=>document.querySelector("#lab-pair-text").textContent.includes("3% goal"));
    await page.locator('[data-pane="real"]').click();
    assert((await q("diff").textContent()).includes("-$0.02"));
    await q("round").selectOption({index:1});
    assert.equal(await q("net").inputValue(),"");
    await q("finish").click();
    await q("continue").click();
    assert(await q("confirm").isHidden());
    await page.locator('a[href="#recipes"]').first().click();
    assert(await page.locator("#quiet-sort").isVisible());
    assert.deepEqual(errors,[]);
    console.log(kind,"budget, four slots, filters, keyboard, widths, comparison, privacy, finish cancel passed");
  } finally { await browser.close(); }
})().catch(err => {console.error(err);process.exitCode=1;});
