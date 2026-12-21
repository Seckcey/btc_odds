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
    const menu = name => page.getByRole("navigation", {name: "Main menu"}).getByRole("link", {name, exact: true});
    await menu("Research").click();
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
    const noWorker = async r => {
      const reply = await r.fetch(), body = await reply.json();
      for (const key of ["at", "state", "shadow", "setup", "private_days", "private_goal", "weekly", "month", "waiting", "limit",
        "committed", "days", "ideas", "ideas_waiting", "queue_left_out", "idea_run", "scores", "next"]) body[key] = null;
      body.online = body.scores_current = false;
      body.queue = [];
      body.models = body.models.map(({id, name, provider, on}) => ({id, name, provider, on, status: "Unverified",
        note: "The analyst worker has not reported yet", last: null, spent: null, unpriced: 0, reserved: null, limit: null,
        estimate: null, basis: null, next: null}));
      await r.fulfill({response: reply, json: body});
    };
    await page.route(overview, noWorker);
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
    await page.selectOption("#analysts-right", {label: "Opus 5.6"});
    await page.getByRole("region", {name: "Head to head"}).waitFor();
    assert.equal(await toggle("Opus 5.6").getAttribute("aria-checked"), "true");
    assert.equal(await toggle("Opus 5.5").count(), 0);

    // Spending by the replaced model stays in this month's total and is named there.
    assert.equal(await switches.getByText(/Includes earlier calls/).count(), 0);
    await page.route(overview, async r => {
      const reply = await r.fetch(), body = await reply.json();
      body.models.find(m => m.name === "Opus 5.6").earlier = ["Opus 5.5"];
      await r.fulfill({response: reply, json: body});
    });
    await reopen();
    await switches.getByText("Includes earlier calls by Opus 5.5", {exact: true}).waitFor();
    await page.unroute(overview);
    await reopen();
    await page.waitForFunction(() => !document.getElementById("analysts-switches").textContent.includes("Includes earlier calls"));

    // Until the upgraded worker reports, an older report is not shown as the new model's result.
    const compared = page.locator("#analysts-scores");
    await page.route(overview, async r => {
      const reply = await r.fetch(), body = await reply.json();
      const id = body.models.find(m => m.name === "Opus 5.6").id;
      for (const group of [body.scores, ...body.scores.pairs]) {
        if (!group.models[id]) continue;
        group.models["claude-opus-5-5"] = group.models[id];
        delete group.models[id];
      }
      body.scores.everyone = null;
      body.scores_current = false;
      await r.fulfill({response: reply, json: body});
    });
    await reopen();
    await compared.getByText("Updating after a switch or model change.", {exact: true}).waitFor();
    await compared.getByText("This comparison appears after the analyst worker reports.", {exact: true}).waitFor();
    assert.equal(await compared.getByRole("region", {name: "Reliability"}).getByRole("rowheader", {name: "Opus 5.6"}).count(), 0);
    assert(!/claude-opus|Opus 5\.5/.test(await compared.innerText()), "replaced model in the comparison");
    assert.equal(await page.locator("#analysts [role=switch]").count(), 6);
    await page.unroute(overview);
    await reopen();
    await compared.getByRole("region", {name: "Head to head"}).waitFor();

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

    // Settings opens from the keyboard and takes over the one set of controls.
    const settings = page.locator("#settings"), mornings = [];
    const settled = (place, name, on) => page.locator(`${place} [role=switch][aria-label="${name}"][aria-checked=${on}]:enabled`).waitFor();
    const master = (place, label) => page.locator(place + " #analysts-pause:enabled", {hasText: label}).waitFor();
    const all = () => page.locator("[role=switch]").evaluateAll(nodes => nodes.map(n => n.getAttribute("aria-label") + " " + n.getAttribute("aria-checked")));
    await menu("Settings").focus();
    await page.keyboard.press("Enter");
    await settled("#settings", "Sol 6.2", false);
    assert.equal(new URL(page.url()).hash, "#settings");
    assert.equal(await menu("Settings").getAttribute("aria-current"), "page");
    assert.equal(await page.locator("#research").isVisible(), false);
    assert.equal(await page.locator("[role=switch]").count(), 6);
    assert(await page.evaluate(() => {
      const ids = [...document.querySelectorAll('[id^="analysts"], [id^="settings"]')].map(n => n.id);
      return ids.length === new Set(ids).size;
    }), "duplicate id");
    await settings.getByText(/Paid requests need credits in your own account/).waitFor();
    await settings.getByText("Spent this month", {exact: true}).waitFor();
    await settings.getByText(/Rates verified/).first().waitFor();
    assert(!/Provisional|Analyst [A-D]\b|Paper results/.test(await settings.innerText()), "report text in Settings");

    // Choices and the master pause survive a hard reload that lands directly on Settings.
    page.on("request", r => { if (/\/analysts\/day\//.test(r.url())) mornings.push(r.url()); });
    await toggle("Sol 6.2").focus();
    await page.keyboard.press("Enter");
    await settled("#settings", "Sol 6.2", true);
    await page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "Sol 6.2");
    const choices = await all();
    await page.locator("#analysts-pause").click();
    await master("#settings", "Resume calls");
    assert.deepEqual(await all(), choices);
    await page.reload();
    await master("#settings", "Resume calls");
    await settings.getByText(/Calls are paused\. Your choices below are kept/).waitFor();
    assert.deepEqual(await all(), choices);
    assert.deepEqual(mornings, [], "Settings asked for a morning");

    // The link opens the analysts in Research. Back and forward keep the same controls and choices.
    await settings.getByRole("link", {name: /Read the analysts/}).click();
    await master("#analysts", "Resume calls");
    await brief.getByText("Provisional · collecting new rounds", {exact: true}).waitFor();
    assert.deepEqual(await all(), choices);
    await page.goBack();
    await master("#settings", "Resume calls");
    await page.goForward();
    await master("#analysts", "Resume calls");
    await page.goBack();
    await master("#settings", "Resume calls");
    assert.deepEqual(await all(), choices);
    await page.locator("#analysts-pause").click();
    await master("#settings", "Pause all calls");
    assert.deepEqual(await all(), choices);

    // A save still in progress follows the owner to the other page and is sent once.
    let release, writes = 0;
    const held = new Promise(resolve => { release = resolve; });
    await page.route("**/analysts/switch", async r => { writes++; await held; await r.continue(); });
    await toggle("Sol 6.2").click();
    await menu("Research").click();
    await page.locator("#analysts #analysts-pause").waitFor();
    assert.equal(await page.locator("#analysts-pause").isEnabled(), false);
    release();
    await settled("#analysts", "Sol 6.2", false);
    assert.equal(writes, 1);
    await page.unroute("**/analysts/switch");

    // A review refused after the owner has moved to Settings is reported in Research only.
    const refusal = "The review was not saved. Try again.", researchError = page.locator("#analysts #analysts-research-error");
    let answer, reviews = 0;
    const delayed = new Promise(resolve => { answer = resolve; });
    await page.route("**/analysts/review", async r => { reviews++; await delayed; await r.fulfill({status: 503, json: {error: refusal}}); });
    await supported.locator("select").selectOption("reject|weak_mechanism");
    await commit.click();
    await menu("Settings").click();
    await page.locator("#settings #analysts-pause:disabled").waitFor();
    answer();
    await settled("#settings", "Sol 6.2", false);
    assert.equal(await page.locator("#settings #analysts-error").textContent(), "");
    assert.equal(await settings.getByText(refusal).count(), 0);
    // An unrelated switch change does not clear it.
    for (const on of [true, false]) {
      await toggle("Sol 6.2").click();
      await settled("#settings", "Sol 6.2", on);
    }
    await menu("Research").click();
    await researchError.filter({hasText: refusal}).waitFor();
    assert.equal(await page.locator("#analysts #analysts-error").textContent(), "");
    assert.equal(await supported.locator("select").inputValue(), "reject|weak_mechanism");
    assert.equal(reviews, 1);
    // A dropped connection points to the result below, not to a setting. This newer route wins until both are removed.
    await page.route("**/analysts/review", r => r.abort());
    await commit.click();
    await settled("#analysts", "Sol 6.2", false);
    assert.equal(await researchError.textContent(), "The request could not be confirmed. Check the result below before trying again.");
    assert.equal(await supported.locator("select").inputValue(), "reject|weak_mechanism");
    // The next successful review clears it.
    await page.unroute("**/analysts/review");
    await commit.click();
    await settled("#analysts", "Sol 6.2", false);
    assert.equal(await researchError.textContent(), "");

    // An out-of-date page is refused by the server and keeps showing the stored choices.
    await menu("Settings").click();
    await settled("#settings", "Gemini Neon", false);
    const stored = await all();
    await page.route("**/analysts/switch", r => r.continue({postData: JSON.stringify({...r.request().postDataJSON(), revision: 0})}));
    await toggle("Gemini Neon").click();
    await settings.getByText(/This changed in another window/).waitFor();
    await settled("#settings", "Gemini Neon", false);
    assert.deepEqual(await all(), stored);
    await page.unroute("**/analysts/switch");
    // A refused switch is about the shared controls, so it shows in both places.
    await menu("Research").click();
    await page.locator("#analysts #analysts-error", {hasText: "This changed in another window"}).waitFor();
    await menu("Settings").click();
    await page.locator("#settings #analysts-error", {hasText: "This changed in another window"}).waitFor();

    // A failed read keeps the last known choices and says they may be old.
    await page.route(overview, r => r.fulfill({status: 503, json: {error: "The analyst settings could not be read."}}));
    await menu("Current round").click();
    await menu("Settings").click();
    await settings.getByText(/could not be read\. Settings shown here may be out of date/).waitFor();
    assert.deepEqual(await all(), stored);
    await page.unroute(overview);

    // Without a worker or any report, Settings still loads and saves.
    await page.route(overview, noWorker);
    mornings.length = 0;
    await page.reload();
    await settings.getByText(/It has not reported yet/).waitFor();
    assert.deepEqual(await all(), stored);
    for (const on of [true, false]) {
      await toggle("Gemini Neon").click();
      await settled("#settings", "Gemini Neon", on);
    }
    assert.deepEqual(mornings, []);
    await page.unroute(overview);
    await page.reload();
    await settings.getByText("Spent this month", {exact: true}).waitFor();

    for (const width of [1440, 768, 390, 320]) {
      await page.setViewportSize({width, height: 840});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), "Settings overflow at " + width);
      if (width > 390) continue;
      assert(await settings.locator(".lab-table").evaluate(n => n.scrollWidth <= n.clientWidth + 1), "switches need sideways scrolling at " + width);
      for (const node of await settings.getByRole("switch").all()) {
        const box = await node.boundingBox();
        assert(box.height >= 44 && box.x >= 0 && box.x + box.width <= width, "switch out of reach at " + width);
      }
      const last = await settings.getByRole("switch").last().boundingBox();
      const credit = await settings.getByText(/does not show your credit balance/).boundingBox();
      assert(credit.y > last.y, "credit note above the switches at " + width);
    }
    await page.setViewportSize({width: 1280, height: 840});
    await menu("Research").click();
    await open();
    await brief.getByText("Provisional · collecting new rounds", {exact: true}).waitFor();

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

    // A signed-out visitor gets the sign-in page. The demo without sign-in has no Settings at all.
    const guest = await (await browser.newContext()).newPage();
    await guest.goto(origin + "/#settings");
    assert.equal(new URL(guest.url()).pathname, "/login");
    assert.equal(await guest.locator("#settings, [role=switch]").count(), 0);
    await guest.goto("http://127.0.0.1:8109/#settings");
    await guest.locator("#today").waitFor();
    assert.equal(await guest.locator('#settings, [role=switch], a[href="#settings"], script[src*="analysts"]').count(), 0);

    // An open Settings page returns to sign-in by itself after the session ends. Its next read is at most 15 seconds away.
    await menu("Settings").click();
    await settled("#settings", "Astra 6.3", true);
    await page.context().clearCookies();
    await page.waitForURL(/\/login/, {timeout: 20000});
    console.log("Settings navigation, shared controls, analyst switches, persistence, save failures, missing days, stale reports, no worker, blind scoring, comparison, review and widths passed");
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
