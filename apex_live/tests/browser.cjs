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
    // The page finds out by itself how much is left. A budget above that is refused before it is sent, and a correction clears it.
    await page.locator('#left[data-left="125.00"]').filter({hasText:"Kalshi balance $125.00 − $0.00 in the slots"}).waitFor();
    const second = page.locator("#slot-2");
    assert.equal(await second.locator(".give").innerText(),"Left to give: $125.00");
    await second.locator("select").selectOption("settle");
    await second.locator("[name=quantity]").fill("5");
    await second.locator("[name=budget]").fill("125.01");
    assert.match(await second.locator(".estimate").innerText(),/^Only \$125\.00 is left to give\. Choose a smaller budget/);
    await second.locator(".start").click();
    assert(!(await second.locator("[name=budget]").evaluate(e => e.validity.valid)));
    assert.equal(await page.locator(".slot .on").count(),0);
    await second.locator("[name=budget]").fill("125");
    assert(await second.locator("[name=budget]").evaluate(e => e.validity.valid));
    assert.match(await second.locator(".estimate").innerText(),/^One buy costs/);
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
    // A share that can't pay for one contract at the recipe's lowest price is refused before it is sent.
    await five.locator("select").selectOption("second_opinion");
    await five.locator("[name=budget]").fill("41.54");
    assert.equal(await five.locator(".estimate").innerText(),
      "Not enough cash for one contract. This recipe spends at most 2% of it at a time, so the slot needs at least $41.55.");
    await five.locator(".start").click();
    assert(!(await five.locator("[name=quantity]").evaluate(e => e.validity.valid)));
    assert.equal(await page.locator(".slot .on").count(),0);
    await five.locator("[name=budget]").fill("41.55");
    assert.match(await five.locator(".estimate").innerText(),/^Spends up to \$0\.83 .*may be too little for one contract\.$/);
    assert(await five.locator("[name=quantity]").evaluate(e => e.validity.valid));
    // A cheap leader that buys in steps says so when its small ones are too small.
    await five.locator("select").selectOption("build_up");
    await five.locator("[name=budget]").fill("100");
    assert.match(await five.locator(".estimate").innerText(),/^Spends up to \$3\.50 with fees on the first purchase, and never more than 100 contracts\. Its smallest purchases may be too little/);
    assert.match(await five.locator(".rule").innerText(),/two of the six reasons agree.*waits for the result/);
    await five.scrollIntoViewIfNeeded();
    await page.screenshot({path:"/out/five-setup.png"});
    await five.locator("select").selectOption("no_stop");
    assert.equal(await five.locator(".size-label").innerText(),"Contracts per buy");
    // An empty slot suggests no budget. A size that its cash can never buy is refused before it is sent.
    const third = page.locator("#slot-3");
    assert.equal(await third.locator("[name=budget]").inputValue(),"");
    await third.locator("select").selectOption("settle");
    await third.locator("[name=quantity]").fill("25");
    assert.match(await third.locator(".estimate").innerText(),/^One buy costs \$22\.79 to \$24\.04 with fees\.$/);
    await third.locator("[name=budget]").fill("20.90");
    assert.match(await third.locator(".estimate").innerText(),/^Not enough cash\. One buy costs \$22\.79 .* Use 21 or fewer\.$/);
    await third.locator(".start").click();
    assert(!(await third.locator("[name=quantity]").evaluate(e => e.validity.valid)));
    assert.equal(await page.locator(".slot .on").count(),0);
    await third.locator("[name=budget]").fill("23");
    assert.match(await third.locator(".estimate").innerText(),/only when the price is low\. Use 23 or fewer to cover the highest price/);
    assert(await third.locator("[name=quantity]").evaluate(e => e.validity.valid));
    await third.locator("[name=budget]").fill("30");
    assert.match(await third.locator(".estimate").innerText(),/can cost all of that. After one, this slot may not have enough for this size/);
    await third.locator("[name=budget]").fill("46");
    assert.match(await third.locator(".estimate").innerText(),/After one, this slot may not have enough for this size/);
    await third.locator("[name=budget]").fill("90");
    assert.match(await third.locator(".estimate").innerText(),/A lost trade can cost all of that\. Practice used 100 contracts/);
    // The form and the desk agree to the last digit. test_slot_care.py has the same numbers.
    const enough = await third.locator("form.setup").evaluate((form, rows) => {
      const {budget, quantity} = form.elements;
      budget.disabled = true;
      const ok = (n, money) => {
        quantity.value = n;
        budget.dataset.cash = money;
        quantity.dispatchEvent(new Event("input", {bubbles:true}));
        return quantity.validity.valid;
      };
      const answers = rows.map(([n, exact, less]) => [ok(n, exact), ok(n, less)]);
      budget.disabled = false;
      return answers;
    }, [[1,"0.9212","0.92119"],[7,"6.3879","6.38789"],[25,"22.7880","22.78799"],[100,"91.1219","91.12189"]]);
    assert.deepEqual(enough, Array(4).fill([true,false]));
    assert.match(await page.locator("#needs.calm").innerText(),/No slot is running/);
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
    assert.match(await page.locator("#left").innerText(),/\$110\.00[\s\S]*Kalshi balance \$125\.00 − \$15\.00 in the slots/);
    assert.match(await first.innerText(),/Counting since Dec 18, 6:05 PM, from \$15\.00\./);
    // A form that is being filled in stays as it is, but the amount next to it follows.
    await second.locator("[name=budget]").fill("111");
    await second.locator("[name=budget]").evaluate(e => { document.getElementById("left").dataset.left = "200.00"; e.dispatchEvent(new Event("input", {bubbles:true})); });
    assert(await second.locator("[name=budget]").evaluate(e => e.validity.valid));
    await second.locator(".give").filter({hasText:"$110.00"}).waitFor();
    assert.equal(await second.locator("[name=budget]").inputValue(),"111");
    assert(!(await second.locator("[name=budget]").evaluate(e => e.validity.valid)));
    for (let i=2;i<=4;i++) {
      const slot = page.locator("#slot-"+i);
      await slot.locator("select").selectOption(["","", "build_up","gap250_pct25","no_stop"][i]);
      await slot.locator("[name=budget]").fill("25");
      await slot.locator("[name=quantity]").fill("10");
      await slot.locator(".start").click();
      await slot.locator(".on").waitFor();
    }
    assert.equal(await page.locator(".slot .on").count(),4);
    assert.equal(await page.locator("#left").getAttribute("data-left"),"35.00");
    assert.match(await page.locator("#slot-3").innerText(),/\$250 gap, 25% of money[\s\S]*Up to 25% of its cash, at most 10 contracts/);
    assert.match(await page.locator("#slot-2").innerText(),/Build-up[\s\S]*Up to 3\.5% of its money per round, in up to 4 buys, at most 10 contracts per buy/);
    await page.locator("#slot-2 .stop").click();
    assert.equal(await page.locator(".slot .on").count(),3);
    await page.locator("#round-price").filter({hasText:"97,150"}).waitFor();
    await page.screenshot({path:"/out/desktop.png",fullPage:true});
    await page.setViewportSize({width:375,height:812});
    await page.screenshot({path:"/out/mobile.png",fullPage:true});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    const net = await page.locator("#activity th").filter({hasText:"Net"}).boundingBox();
    assert(net.x + net.width <= 375, "The result of a trade is visible without scrolling sideways");
    // The bar with the stop button stays in view, and hides nothing that a link jumps to.
    await page.evaluate(()=>document.querySelector("#slot-4").scrollIntoView());
    const bar = await page.locator("nav").boundingBox(), card = await page.locator("#slot-4").boundingBox();
    assert(bar.y >= 0 && bar.y < 2 && card.y >= bar.y + bar.height);
    await page.screenshot({path:"/out/mobile-bar.png"});
    await page.locator("nav .stop").click();
    assert.equal(await page.locator(".slot .on").count(),0);
    assert.deepEqual(errors,[]);
    console.log("PASS: chart, popup, draft, four starts, independent and global stop, responsive width");
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
