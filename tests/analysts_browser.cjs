/* Synthetic analysts_preview.py on isolated loopback. Restart the preview before each run. */
const {chromium, webkit} = require("playwright");
const assert = require("node:assert/strict");
const origin = "http://127.0.0.1:8108";
(async () => {
  const browser = await ({chromium, webkit}[process.argv[2] || "chromium"]).launch();
  try {
    // A browser far from Pacific time must still show the schedule in Pacific time.
    const page = await browser.newPage({timezoneId: "UTC"});
    page.setDefaultTimeout(8000);
    const errors = [], outside = [];
    page.on("pageerror", e => errors.push(e.message));
    page.on("request", r => { if (!r.url().startsWith(origin) && !r.url().startsWith("data:")) outside.push(r.url()); });
    await page.goto(origin + "/login");
    await page.fill("#username", "tester");
    await page.fill("#password", "synthetic-owner-only");
    await page.click("button[type=submit]");
    await page.locator('a[href="#research"]').click();
    const open = () => page.getByRole("button", {name: "Analysts", exact: true}).click();
    await open();

    // Switches keep their state across a reload and work from the keyboard.
    const toggle = name => page.getByRole("switch", {name, exact: true});
    await toggle("Astra 6.3").waitFor();
    assert.equal(await page.locator("#analysts [role=switch]").count(), 6);
    assert.equal(await toggle("Astra 6.3").getAttribute("aria-checked"), "true");
    assert.equal(await toggle("Sol 6.2").getAttribute("aria-checked"), "false");
    await toggle("Sol 6.2").focus();
    await page.keyboard.press("Enter");
    await page.locator('#analysts-switches [aria-label="Sol 6.2"][aria-checked=true]').waitFor();
    await page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "Sol 6.2");
    await page.reload();
    await open();
    await page.locator('#analysts-switches [aria-label="Sol 6.2"][aria-checked=true]').waitFor();

    // A failed save is reported and the stored setting stays on screen.
    await page.route("**/analysts/switch", r => r.fulfill({status: 503, json: {error: "The change was not saved. The previous setting still applies."}}));
    await toggle("Sol 6.2").click();
    await page.getByText("The change was not saved. The previous setting still applies.").waitFor();
    assert.equal(await toggle("Sol 6.2").getAttribute("aria-checked"), "true");
    await page.unroute("**/analysts/switch");

    // Times name the Pacific zone and the rates show when they were checked.
    const switches = page.locator("#analysts-switches");
    await switches.getByText(/7:05\s*AM P[SD]T/).first().waitFor();
    await switches.getByText(/Rates verified Dec 20, 2026/).first().waitFor();
    const reopen = async () => {
      await page.getByRole("button", {name: "Daily briefing", exact: true}).click();
      await open();
    };

    // A missing morning affects only its own section. Controls still load and save.
    await page.route("**/analysts/day/*", r => r.fulfill({status: 404, json: {error: "No briefing is saved for this day."}}));
    await page.reload();
    await open();
    await page.locator("#analysts-brief").getByText(/No briefing is saved for this day/).waitFor();
    await toggle("Sol 6.2").click();
    await page.locator('#analysts-switches [aria-label="Sol 6.2"][aria-checked=false]').waitFor();
    await toggle("Sol 6.2").click();
    await page.locator('#analysts-switches [aria-label="Sol 6.2"][aria-checked=true]').waitFor();
    await page.unroute("**/analysts/day/*");
    await reopen();

    // An old report never promises that nothing is being sent, and pause stays available.
    const overview = /\/api\/practice\/analysts$/;
    await page.route(overview, async r => {
      const reply = await r.fetch(), body = await reply.json();
      body.online = false;
      body.models[0].unpriced = 1;
      body.models[0].reserved = "0.25";
      await r.fulfill({response: reply, json: body});
    });
    await reopen();
    const status = page.locator("#analysts-status");
    await page.waitForFunction(() => document.getElementById("analysts-status").textContent.includes("Worker status unknown"));
    assert(!/requests are being sent/i.test(await status.innerText()));
    assert.equal(await page.locator("#analysts-pause").isEnabled(), true);
    await switches.locator(".lab-metrics").getByText(/^At least \$/).first().waitFor();
    await page.unroute(overview);
    await reopen();
    await page.waitForFunction(() => !document.getElementById("analysts-status").textContent.includes("unknown"));

    // Before any worker has reported, all six switches still show and save.
    await page.route(overview, async r => {
      const reply = await r.fetch(), body = await reply.json();
      for (const key of ["at", "state", "shadow", "setup", "private_days", "private_goal", "weekly", "month", "waiting", "limit",
        "committed", "days", "ideas", "ideas_waiting", "queue_left_out", "idea_run", "scores", "next"]) body[key] = null;
      body.online = body.scores_current = false;
      body.queue = [];
      body.models = body.models.map(({id, name, provider, on}) => ({id, name, provider, on, status: "Unverified",
        note: "The analyst worker has not reported yet", last: null, spent: null, unpriced: 0, reserved: null, limit: null,
        estimate: null, basis: null, next: null}));
      await r.fulfill({response: reply, json: body});
    });
    await reopen();
    await page.locator("#analysts-brief").getByText(/No morning fact sheet has been saved yet/).waitFor();
    assert.match(await status.innerText(), /It has not reported yet/);
    await page.locator("#analysts-queue").getByText(/setting is unknown/).waitFor();
    assert.equal(await page.locator("#analysts [role=switch]").count(), 6);
    for (const on of [true, false]) {
      await toggle("Gemini Neon").click();
      await page.locator(`#analysts-switches [aria-label="Gemini Neon"][aria-checked=${on}]`).waitFor();
    }
    await page.unroute(overview);
    await reopen();
    await page.waitForFunction(() => !document.getElementById("analysts-status").textContent.includes("unknown"));

    // The engine's own label comes first. Names stay hidden until every answer has a score.
    const brief = page.locator("#analysts-brief");
    await brief.getByText("Provisional · collecting new rounds", {exact: true}).waitFor();
    assert.equal(await brief.getByRole("heading", {name: /^Analyst [A-D]$/}).count(), 4);
    assert.equal(await brief.getByRole("heading", {name: "Astra 6.3"}).count(), 0);
    for (const name of ["A", "B", "C", "D"]) {
      await page.getByRole("group", {name: "How useful was Analyst " + name + ", from 1 to 5"}).getByRole("button", {name: "4 of 5"}).click();
      await page.waitForFunction(n => ![...document.querySelectorAll("#analysts-brief .analysts-score")]
        .some(g => g.getAttribute("aria-label").includes("Analyst " + n + ",")), name);
    }
    await brief.getByRole("heading", {name: "Astra 6.3"}).waitFor();
    await page.selectOption("#analysts-show", {label: "Statistics template"});
    assert.equal(await brief.locator("article").count(), 1);

    // Carbon joined late, so its shared history with Astra is short.
    await page.selectOption("#analysts-left", {label: "Astra 6.3"});
    await page.selectOption("#analysts-right", {label: "Gemini Carbon"});
    await page.getByText(/too little overlap/).first().waitFor();
    await page.selectOption("#analysts-right", {label: "Opus 5.5"});
    await page.getByRole("region", {name: "Head to head"}).waitFor();

    // Drafts hide their author until a decision and unsupported ones cannot be approved.
    const drafts = page.locator("#analysts-queue article");
    assert.equal(await drafts.count(), 2);
    const unsupported = drafts.filter({hasText: "time-of-day filter"});
    assert.equal(await unsupported.locator("option").filter({hasText: "Approve"}).count(), 0);
    const supported = drafts.filter({hasNotText: "time-of-day filter"});
    await supported.getByText(/Name hidden until you decide/).first().waitFor();
    // Nothing is preselected, and a pick survives the redraws caused by another change.
    const commit = supported.getByRole("button", {name: "Save decision"});
    assert.equal(await commit.isEnabled(), false);
    await supported.locator("select").selectOption("reject|weak_mechanism");
    await toggle("Sol 6.2").click();
    await page.locator('#analysts-switches [aria-label="Sol 6.2"][aria-checked=false]').waitFor();
    assert.equal(await supported.locator("select").inputValue(), "reject|weak_mechanism");
    await supported.locator("select").selectOption("approve|distinct_and_testable");
    await commit.click();
    await supported.getByText("Approved for a catalogue release", {exact: true}).waitFor();
    await page.getByRole("heading", {name: "Paper results · Pending"}).waitFor();

    assert.equal(await page.locator("#analysts :is(img, script, iframe)").count(), 0);
    for (const width of [1440, 768, 390, 320]) {
      await page.setViewportSize({width, height: 840});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), "overflow at " + width);
    }
    await page.getByRole("button", {name: "Daily briefing", exact: true}).click();
    assert.equal(await page.locator("#analysts").isVisible(), false);
    assert.equal(await page.locator("#research-status").isVisible(), true);
    assert.deepEqual(errors, []);
    assert.deepEqual(outside, []);
    console.log("Analyst switches, persistence, save failures, missing days, stale reports, no worker, blind scoring, comparison, review and widths passed");
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
