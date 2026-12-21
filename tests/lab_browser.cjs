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
    const offset = kind === "chromium" ? 60000 : -10000;
    await page.addInitScript(ms => {
      const actual = Date.now.bind(Date);
      Date.now = () => actual() + ms;
    }, offset);
    await page.goto("http://127.0.0.1:8107/#lab");
    await q("new").click();
    const instructions = await q("plan").innerText();
    assert(instructions.includes("at least 7 days") && instructions.includes("without a challenge verdict"));
    await q("days").selectOption("1");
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
    let releaseScores, started;
    const gate = new Promise(resolve=>{ releaseScores=resolve; });
    const loading = new Promise(resolve=>{ started=resolve; });
    await page.route("**/api/practice/lab/*/scores",async route=>{
      started();
      await gate;
      await route.continue();
    },{times:1});
    let showRun = false;
    await page.route("**/api/practice/lab/status", async route => {
      const response = await route.fetch();
      const json = await response.json();
      if (json.id && !showRun) {
        await route.fulfill({response,json:{...json,id:null,finished:true,runs:[]}});
      } else await route.fulfill({response});
    });
    await q("submit").click();
    await page.waitForFunction(()=>document.querySelector("#lab-status").textContent.includes("Waiting for the lab"));
    assert(await q("new").isDisabled());
    showRun = true;
    await Promise.race([loading,page.waitForTimeout(7500).then(()=>{throw Error("scores timeout");})]);
    assert(await q("finish").evaluate(button => button.hidden));
    releaseScores();
    await q("finish").waitFor({state:"visible"});
    await q("table").locator("tbody tr").first().waitFor();
    assert.equal(await q("table").locator("tbody tr").count(),37);
    assert((await q("archive").locator("option:checked").textContent()).endsWith("1 day"));
    assert((await q("summary").textContent()).includes("rankings only, no verdict"));
    await q("sort").selectOption("day");
    await q("filter").selectOption("ready");
    assert.equal(await q("table").locator("tbody tr").count(),35);
    await q("filter").selectOption("one");
    assert(await q("table").locator("tbody tr").count()<35);
    await q("filter").selectOption("");
    await page.evaluate(() => {
      const b = {groups:{a:"a",b:"b"},plan:{budget:"50"},catalog:[],scores:{}};
      for(const key of ["a","b"]) {
        b.catalog.push({key,name:key,desk:true});
        b.scores[key]={prior:{rounds:0},day:{trades:key==="a"?5:0,net:key==="a"?"-3":"0",rounds:96,
          known:96,states:{},pending:0,drop:0,clean_trades:0,wins:0}};
      }
      PracticeResults.table(b);
      document.getElementById("lab-sort").value = "drop";
      b.scores.a.all = {...b.scores.a.day,drop:0.1};
      b.scores.b.all = b.scores.b.day;
      b.finished = true;
      b.rounds = 96;
      b.through = "2026-10-01T00:00:00Z";
      const dayFirst = document.querySelector("#lab-table button").textContent;
      PracticeResults.table(b);
      if(dayFirst !== "b") throw Error("zero-trade daily net ranking");
      if(document.querySelector("#lab-table button").textContent !== "a") throw Error("zero-trade drop ranking");
      b.scores.a.all.trades = b.scores.a.all.clean_trades = 10;
      document.getElementById("lab-sort").value = "all";
      document.getElementById("lab-filter").value = "ready";
      PracticeResults.table(b);
      document.getElementById("lab-filter").value = "";
    });
    assert.equal(await q("table").locator("button").first().textContent(),"a");
    assert((await q("sort").textContent()).includes("Final 24 hours"));
    await q("sort").selectOption("week");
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
    const pairTotal = q("pair-text").locator("strong").first();
    assert.equal(await pairTotal.textContent(),"$0.00");
    assert.equal(await pairTotal.getAttribute("class"),"");
    await q("side").selectOption("yes");
    assert.equal(await q("fees").getAttribute("min"),"0");
    await q("qty").fill("2");
    await q("price").fill("93.1");
    await q("fees").fill("0.02");
    await q("net").fill("0.17");
    await q("verified").check();
    await q("actual").locator("[type=submit]").click();
    assert((await q("diff").textContent()).includes("-$0.02"));
    assert((await q("diff").textContent()).includes("and 0.000¢ per contract"));
    await page.locator('[data-pane="pair"]').click();
    await page.route("**/api/practice/lab/*/goal_3", route=>route.fulfill({status:503,json:{error:"Test outage"}}),{times:1});
    await q("left").selectOption("goal_3");
    await page.waitForFunction(()=>document.querySelector("#lab-pair-text").textContent.includes("unavailable"));
    assert.equal(await q("net").inputValue(),"0.17");
    await page.waitForFunction(()=>document.querySelector("#lab-pair-text").textContent.includes("3% goal"));
    await page.locator('[data-pane="real"]').click();
    assert((await q("diff").textContent()).includes("-$0.02"));
    await q("round").selectOption({index:1});
    assert.equal(await q("net").inputValue(),"");
    assert.equal(await q("actual").getAttribute("autocomplete"),"off");
    await q("side").selectOption("yes");
    await q("net").fill("0.17");
    await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent("pagehide")));
    assert.equal(await q("net").inputValue(),"");
    assert.equal(await q("side").inputValue(),"skip");
    await q("finish").click();
    const endNote = await q("end-note").textContent();
    assert(endNote.includes("less than 24 hours") && !endNote.includes("verdict"));
    await q("continue").click();
    assert(await q("confirm").isHidden());
    await page.route("**/api/practice/lab/status", async route => {
      const response = await route.fetch();
      const json = await response.json();
      json.runs[0].days = 7;
      await route.fulfill({response,json});
    });
    await page.waitForFunction(()=>document.querySelector("#lab-end-note").textContent.includes("receive no challenge verdict"));
    await page.locator('a[href="#recipes"]').first().click();
    // The section becomes visible on hashchange, after the link click resolves.
    await page.locator("#quiet-sort").waitFor({state:"visible"});
    await page.evaluate(() => {
      const b = {finished:true,rounds:672,actual_end:"2026-10-08T00:00:00Z",groups:{a:"a",b:"b"},
        challenge:{known:672,both:60,delta:10},scores:{},pairs:[],catalog:[{key:"a",name:"a"},{key:"b",name:"b"}],
        plan:{slots:[],budget:"80",size:5,days:14,start:"2026-10-01T00:00:00Z",end:"2026-10-15T00:00:00Z",
          baseline:"a",challenger:"b"}};
      PracticeResults.summary(b,null);
      if(!document.getElementById("lab-summary").textContent.includes("Ended early · no verdict")) throw Error("early verdict");
      b.rounds = 96;
      b.plan.days = 1;
      b.plan.budget = "3.30";
      b.plan.slots = [{key:"a",cash:"1.10",size:1},{key:"b",cash:"2.20",size:1}];
      b.scores.a = b.scores.b = b.scores.slot1 = b.scores.slot2 = {all:{net:0,trades:0,states:{}}};
      b.actual_end = b.plan.end = "2026-10-02T00:00:00Z";
      for(const finished of [true,false]) for(const actual_end of [b.plan.end,"2026-10-01T10:00:00Z"]) {
        PracticeResults.summary({...b,finished,actual_end},null);
        const wallet = document.getElementById("lab-wallet").textContent;
        if(!wallet.includes("$0.00 unassigned") || wallet.includes("-$0.00")) throw Error("wallet rounding");
        if(!document.getElementById("lab-summary").textContent.includes("rankings only, no verdict")) throw Error("one-day verdict");
      }
      b.plan.slots.push({key:"a",cash:"1.00",size:1});
      b.plan.budget = "4.30";
      ["0.30","-0.10","-0.20"].forEach((net,i) => {
        b.scores["slot"+(i+1)] = {all:{net,trades:1,states:{}}};
      });
      PracticeResults.summary(b,null);
      const shared = document.querySelector("#lab-summary > div:nth-child(2) strong strong");
      if(shared.className || shared.textContent !== "$0.00") throw Error("break-even total");
    });
    assert.deepEqual(errors,[]);
    console.log(kind,"budget, four slots, filters, keyboard, widths, comparison, privacy, finish cancel passed");
  } finally { await browser.close(); }
})().catch(err => {console.error(err);process.exitCode=1;});
