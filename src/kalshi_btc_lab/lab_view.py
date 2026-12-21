"""Markup for the independent fair-test tab on the signed-in practice dashboard."""

LAB_PAGE = """
<section id="lab" class="glance-section" aria-labelledby="lab-title" hidden>
  <div class="lab-header">
    <div><span class="lab-kicker">PRACTICE ONLY · FAIR TESTS</span>
      <h2 id="lab-title">What works with my budget?</h2>
      <p>Give every recipe the same pretend money. Then see what changes when up to four share one wallet.</p>
    </div>
    <button id="lab-new" class="lab-primary" type="button" aria-controls="lab-plan" aria-expanded="false" disabled>New test</button>
  </div>
  <p id="lab-status" role="status">Checking the practice lab…</p>
  <p id="lab-message" role="alert"></p>
  <form id="lab-plan" class="card" data-token="{{ csrf_token }}" hidden>
    <h3>1 · Give each recipe its own starting amount</h3>
    <p>Copy your chosen amount once. A $100 recipe that loses $20 starts the next round with $80. Use only the amount you intend to test.</p>
    <div class="lab-fields">
      <label>Practice budget ($)<input id="lab-budget" required type="number" step="0.01" min="0.01" max="9999999.99" placeholder="Example 100"></label>
      <label>Contracts per solo buy<input id="lab-size" required type="number" min="1" max="100" value="5"></label>
      <label>Test length<select id="lab-days"><option value="1">1 day · no verdict</option><option value="7" selected>7 days</option><option value="14">14 days</option><option value="30">30 days</option></select></label>
    </div>
    <h3>2 · Pick two recipes to test on new rounds</h3>
    <p>A one-day test ranks recipes without a challenge verdict. For a verdict, complete the full planned test of at least 7 days with at least 50 purchases per recipe on shared clean rounds and known results for both recipes in at least 90% of rounds.</p>
    <div class="lab-fields">
      <label>Current recipe<select id="lab-base" required></select></label>
      <label>Challenger<select id="lab-challenger" required></select></label>
    </div>
    <p>Can the challenger earn more after fees on the same well-recorded rounds? A tie or incomplete test stays visible. The settings are locked for this test.</p>
    <h3>3 · Try your shared setup</h3>
    <p>The same budget now covers all slots together. Pick a recipe, its share of the budget and how many contracts to try to buy at a time.</p>
    <div class="lab-fields">
      <label>Number of slots<select id="lab-number"><option>1</option><option selected>2</option><option>3</option><option>4</option></select></label>
      <label>Round spending limit ($)<input type="number" min="0.01" max="9999999.99" step="0.01" id="lab-cap" placeholder="Optional"></label>
      <button type="button" id="lab-split">Split budget evenly</button>
    </div>
    <p>Each order must fit the available cash and round limit including estimated fees and a rounding allowance of 1¢ plus $0.0001 per contract. Only actual purchases and fees count afterward.</p>
    <div id="lab-slots"></div>
    <p id="lab-balance" role="status"></p>
    <p>Starts at the next full round. With under 10 seconds left, we allow one more round for setup. The original 37 accounts keep running unchanged.</p>
    <button id="lab-submit" class="lab-primary" type="submit">Start a practice test</button>
    <button id="lab-cancel" type="button">Cancel</button>
    <p id="lab-plan-error" role="alert"></p>
  </form>
  <div id="lab-empty" class="card" hidden>
    <h3>Start with a fair comparison</h3>
    <p>Enter one starting amount and choose your slots. The test keeps running when you close this page. For existing results, open <a href="#recipes">Practice recipes</a>.</p>
  </div>
  <div id="lab-run" hidden>
    <div class="lab-fields">
      <label>Saved tests<select id="lab-archive"></select></label>
      <button type="button" id="lab-finish" hidden>Finish after this round</button>
    </div>
    <div id="lab-confirm" class="lab-callout" hidden>
      <p id="lab-end-note">Tests ended early receive no challenge verdict. History stays saved and open trades still settle.</p>
      <button id="lab-end" type="button">End this practice test</button>
      <button id="lab-continue" type="button">Keep testing</button>
    </div>
    <p id="lab-dates"></p>
    <div class="lab-metrics" id="lab-summary"></div>
    <div id="lab-sections" role="group" aria-label="Choose an analysis">
      <button data-pane="solo" aria-pressed="true">All recipes</button>
      <button data-pane="desk" aria-pressed="false">Shared wallet</button>
      <button data-pane="pair" aria-pressed="false">Compare two</button>
      <button data-pane="real" aria-pressed="false">Check a real trade</button>
    </div>
    <section id="lab-solo" class="card lab-pane">
      <h3>Which recipes left more money?</h3>
      <div class="lab-fields">
        <label>Show me<select id="lab-sort">
          <option value="week">Best this week · 7 days</option>
          <option value="day">Hot · last 24 hours</option>
          <option value="preview">Last 6 hours · preview</option>
          <option value="all">Most profit · whole test</option>
          <option value="cool">Cooling off · day vs prior day</option>
          <option value="drop">Smallest drop · whole test</option>
          <option value="fees">Lowest fees per dollar spent</option>
          <option value="trades">Most finished trades</option>
          <option value="robust">Without 3 best rounds</option>
          <option value="name">Recipe name</option>
        </select></label>
        <label>Recipe group<select id="lab-group">
          <option value="">All 37</option><option value="first">First five</option><option value="goals">Profit goals</option>
          <option value="time">When to sell</option><option value="loss">Loss triggers</option><option value="lower">Lower prices</option>
          <option value="fills">Simulated stress</option><option value="size">Order size</option><option value="execution">Order timing</option>
        </select></label>
        <label>Evidence<select id="lab-filter"><option value="">Show everyone</option><option value="ready">Enough data to rank</option><option value="early">Needs more data</option><option value="cash">Skipped for cash</option><option value="one">One per matching rule</option></select></label>
      </div>
      <p id="lab-explain"></p>
      <div class="lab-table" id="lab-table" tabindex="0" role="region" aria-label="Sortable recipe results"></div>
      <details><summary>How to read the numbers</summary>
        <p>All copies start with the same cash. The default comparison ranks by gain after fees divided by the starting amount. Ties favor the smaller drop from a previous high. The table also shows the dollar result. The two stress tests stay separate.</p>
        <p>A week or more needs 50 clean trades. The day view and shorter completed tests need at least 24 hours and 10 clean trades. Both need at least 90% of rounds known. These display rules still leave uncertainty. A hot day can be luck. The six-hour view is always a preview.</p>
        <p>“Without best 3” removes the three largest winning rounds. A dash means too few wins or no other trades. “1¢ worse” subtracts one cent per contract bought. Both keep later decisions unchanged. Drop measures the largest slide from an earlier high after fees.</p>
        <p>All copies try once at the price available after an estimated 1¼-second check and ¼-second order trip. Partial purchases count. Size and timing variations can become identical. Two extra practice cases test slower orders or half the visible supply. Real fills can differ.</p>
      </details>
    </section>
    <section id="lab-desk" class="card lab-pane" hidden>
      <h3>Did the slots help each other?</h3>
      <div id="lab-wallet"></div>
      <p>All slots draw from one starting amount. Pending orders reserve cash. Selling gives cash back, but the purchase still counts against the round limit. The first purchase sets the direction. Slots check in order, retry on later quotes and wait for unsettled money.</p>
    </section>
    <section id="lab-pair" class="card lab-pane" hidden>
      <h3>What changed between two recipes?</h3>
      <div class="lab-fields"><label>First recipe<select id="lab-left"></select></label><label>Second recipe<select id="lab-right"></select></label></div>
      <div id="lab-pair-text" role="status"></div>
    </section>
    <section id="lab-real" class="card lab-pane" hidden>
      <h3>Where did practice and real life differ?</h3>
      <p>Choose a completed round and the matching practice slot. Enter the numbers from your real desk for this round. These figures stay in this page until you leave or clear them. No login, key or account connection is needed.</p>
      <form id="lab-actual" autocomplete="off">
        <div class="lab-fields">
          <label>Matching slot<select id="lab-match"></select></label>
          <label>Practice round<select id="lab-round"></select></label>
          <label>Real purchase<select id="lab-side"><option value="skip">No purchase</option><option value="yes">Up (YES)</option><option value="no">Down (NO)</option></select></label>
        </div>
        <div class="lab-fields" id="lab-live-fields" hidden>
          <label>Contracts bought<input type="number" id="lab-qty" min="0.01" step="0.01"></label>
          <label>Average price (¢)<input type="number" id="lab-price" min="0.0001" max="99.9999" step="any"></label>
          <label>Total fees ($)<input type="number" id="lab-fees" min="0" step="any"></label>
          <label>Result after fees ($)<input type="number" id="lab-net" step="any"></label>
          <label>Order time (local, optional)<input type="datetime-local" id="lab-time" step="1"></label>
        </div>
        <label><input id="lab-verified" type="checkbox" required> I checked the round, recipe and order size on the real desk.</label>
        <p id="lab-version"></p>
        <button type="submit">Compare this round</button>
        <button type="button" id="lab-clear">Clear real figures</button>
      </form>
      <div id="lab-diff" role="status"></div>
    </section>
    <section class="card">
      <h3>Why did this recipe buy or skip?</h3>
      <div class="lab-fields"><label>Recipe or slot<select id="lab-detail"></select></label><label>Round<select id="lab-ticker"></select></label></div>
      <div id="lab-story"></div>
    </section>
    <p class="muted">The results describe simulated purchases. Review <a href="#maker-test">fees and missed purchases</a> before drawing conclusions.</p>
  </div>
</section>
"""
