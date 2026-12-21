"""Markup for the Five-Minute Favorites tab on the signed-in practice dashboard."""

FAVORITES_PAGE = """
<section id="favorites" class="glance-section" aria-labelledby="favorites-title" hidden>
  <span class="lab-kicker">PAPER ONLY · AUTOMATIC RESEARCH</span>
  <h2 id="favorites-title">Five-Minute Favorites</h2>
  <p>Does it pay to back the leader five minutes before a game closes? Twenty separate $100 paper wallets try it. Each one waits for a different gap between Bitcoin and the price to beat and spends a different share of its cash. Nothing here can place a real order.</p>
  <p id="favorites-status" role="status">Waiting for the first results…</p>
  <div id="favorites-glance"></div>
  <div id="favorites-both"></div>
  <div id="favorites-views" role="group" aria-label="Choose an experiment">
    <button type="button" data-mode="forward" aria-pressed="false">Forward test · new games</button>
    <button type="button" data-mode="history" aria-pressed="false">History replay · recorded games</button>
  </div>
  <div id="favorites-table"></div>
  <div id="favorites-detail"></div>
  <div id="favorites-coverage"></div>
  <section class="card" aria-labelledby="favorites-rules-title">
    <h3 id="favorites-rules-title">How does it work?</h3>
    <ol>
      <li>At exactly 5:00 left, take the newest Bitcoin index price (BRTI) that had already arrived. It must be at most 3 seconds old.</li>
      <li>Compare it with the price to beat. Above it means Up. Below it means Down. A wallet joins only when the gap reaches its minimum of $150, $200, $250 or $300. An exact match counts.</li>
      <li>Spend 5, 10, 25, 50 or 100 percent of the cash available in that wallet on whole contracts, fees included. The order arrives a quarter second later. It fills only from the offers shown at that moment, and the rest is canceled. A quiet market is fine. If the next update does not show that the price feed was still running, the game counts as missed.</li>
      <li>Hold until Kalshi’s official result. There is no early sale, stop or second try.</li>
    </ol>
    <details>
      <summary>Why are there two experiments?</summary>
      <p><strong>History replay</strong> works through every recorded game from before the forward test began, in order. It uses only what had been received by each cutoff. The rules were picked after these games were recorded, so a good past can be luck.</p>
      <p><strong>Forward test</strong> judges each new game as it happens. It started with the first full game after setup. A cutoff that the worker did not see counts as missed. It never buys late. These results carry more weight.</p>
      <p>Each experiment has its own 20 wallets. Never add the two together, and never add the wallets together, because they bet on the same games.</p>
    </details>
    <details>
      <summary>What do the words mean?</summary>
      <dl>
        <dt>Qualified</dt><dd>The gap was large enough for this wallet. Each one is a bought or a missed opportunity.</dd>
        <dt>Missed</dt><dd>The wallet qualified but bought nothing. Select a combination to see the reasons.</dd>
        <dt>Budget too small</dt><dd>The share of cash could not pay for one contract at the price shown. The wallet keeps trying, because a cheaper contract may fit later.</dd>
        <dt>Bankrupt</dt><dd>No cash is left and nothing is waiting for a result. A balance under $1 is not bankrupt. The rules hold back a cent, so a losing wallet normally ends up with a budget that is too small.</dd>
        <dt>Balance</dt><dd>Available cash plus what open positions cost. Profit counts settled games only.</dd>
        <dt>Worst drop</dt><dd>The largest fall from an earlier high after a settled game.</dd>
      </dl>
    </details>
    <details>
      <summary>What can these results not show?</summary>
      <p>Paper fills cannot show your place in line, hidden orders or how the market would react. Every wallet sees all the offers shown, so large balances look better than they would in real life. A 5 or 10 percent share often buys only a few contracts. With 20 combinations on the same games, the leader is partly luck.</p>
    </details>
  </section>
  <section class="card" aria-labelledby="favorites-evidence-title">
    <h3 id="favorites-evidence-title">Ask an AI analyst to evaluate it</h3>
    <p>The evidence pack holds every figure from both experiments, the rules, the coverage and six questions. Give it to any AI analyst you already use. It has no account details, market tickers or credentials.</p>
    <p>Copying or downloading it sends nothing and costs nothing. The scheduled morning briefings, their scores and their budget do not read this experiment.</p>
    <div class="favorites-actions">
      <button type="button" id="favorites-copy">Copy evidence pack</button>
      <a href="/api/practice/favorites/evidence" download="five-minute-favorites-evidence.txt">Download as text</a>
    </div>
    <p id="favorites-copied" role="status"></p>
    <label id="favorites-manual" hidden>Select this text and copy it<textarea id="favorites-text" rows="8" readonly></textarea></label>
  </section>
</section>
"""
