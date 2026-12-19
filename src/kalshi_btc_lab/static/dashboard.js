function fmt(v, fallback = "--") {
  return (v === null || v === undefined || v === "") ? fallback : String(v);
}

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function kvHtml(rows) {
  return rows
    .map(([k, v, cls]) => `<div class="k">${escapeHtml(k)}</div><div class="v ${escapeHtml(cls || "")}">${escapeHtml(fmt(v))}</div>`)
    .join("");
}

function fmtTimeLeft(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "--";
  const s = Math.max(0, Math.round(Number(sec)));
  const mins = Math.floor(s / 60);
  const rem = s % 60;
  return mins > 0 ? `${mins}m ${String(rem).padStart(2, "0")}s left` : `${rem}s left`;
}

function setPill(id, text, tone) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = `pill-state ${tone}`;
}

function explainBotState(ld, pol, qg, secToClose, acct) {
  if (pol && pol.safety_gate_blocked) {
    return {
      pill: ["Safety Paused", "bad"],
      headline: "This recipe is paused. Review its practice results before continuing.",
    };
  }
  if (qg && qg.harm_stop_triggered) {
    return {
      pill: ["Safety Stop", "bad"],
      headline: "The first 100 practice trades included three losses. The app paused this recipe.",
    };
  }
  if (!ld) {
    return {
      pill: ["Warming Up", "info"],
      headline: "We’re watching prices and waiting for the next check.",
    };
  }
  const act = String(ld.action || "WAIT").toUpperCase();
  const side = ld.side ? String(ld.side).toUpperCase() : "";
  const reason = String(ld.skip_reason || "");
  const tState = acct && acct.decision_ticker_state && (!ld.ticker || acct.decision_ticker_state.ticker === ld.ticker)
    ? acct.decision_ticker_state
    : null;
  const effSide = side || (tState && tState.position_side ? String(tState.position_side).toUpperCase() : "");
  const hasOpenPos = tState
    ? Boolean(tState.has_open_position)
    : (acct && acct.open_episodes_count !== undefined ? Number(acct.open_episodes_count) > 0 : true);
  const hasPendingEntry = tState
    ? Boolean(tState.has_pending_entry)
    : (acct && acct.pending_entries_count !== undefined ? Number(acct.pending_entries_count) > 0 : false);
  const hasPendingExit = tState ? Boolean(tState.has_pending_exit) : (act === "EXIT");

  if ((act === "ENTER" || act === "EXIT" || act === "HOLD") && tState) {
    if (hasOpenPos) {
      if (hasPendingExit) {
        return {
          pill: [`Exiting ${effSide}`, "info"],
          headline: `A buyer offered a good price. We’re checking whether we could sell ${effSide} early.`,
        };
      }
      const soldQty = Number(tState.total_sold_quantity || 0);
      const remQty = Number(tState.open_quantity || 0);
      if (soldQty > 0) {
        return {
          pill: [`Partial Exit ${effSide}`, "good"],
          headline: `We sold ${soldQty} ${effSide} contracts early. We still have ${remQty}.`,
        };
      }
      if (act === "EXIT" || tState.last_sell_order_state === "expired_unfilled" || tState.last_sell_order_state === "cancelled_at_close") {
        return {
          pill: [`Holding ${effSide}`, "good"],
          headline: `The early sale didn’t go through. We still have our ${effSide} contracts.`,
        };
      }
      if (act === "ENTER") {
        return {
          pill: [`Entered ${effSide}`, "good"],
          headline: `We bought ${effSide} with practice money. We can wait for the result without paying a selling fee.`,
        };
      }
      return {
        pill: [`Holding ${effSide}`, "good"],
        headline: `Holding open ${effSide} contracts. We’ll wait for the result unless a buyer offers more.`,
      };
    }
    if (hasPendingEntry) {
      if (act === "ENTER") {
        return {
          pill: [`Submitting ${effSide}`, "info"],
          headline: `We tried to buy ${effSide}. We’re waiting to see whether a seller matched our price.`,
        };
      }
      return {
        pill: ["Order Pending", "info"],
        headline: `We’re waiting to see if the practice ${effSide} purchase went through.`,
      };
    }
    if (tState.last_episode_state === "cancelled_unfilled") {
      return {
        pill: ["Entry Unfilled", "info"],
        headline: `No one sold us ${effSide} at our price in time. We spent nothing.`,
      };
    }
    if (tState.last_episode_state === "closed" && tState.last_episode_filled) {
      if (tState.last_episode_exit_reason && tState.last_episode_exit_reason !== "market_settlement") {
        return {
          pill: [`Cashed Out ${effSide}`, "good"],
          headline: `We sold ${effSide} early. After fees, the buyer offered more than we expected to earn by waiting.`,
        };
      }
      return {
        pill: [`Settled ${effSide}`, "good"],
        headline: `The round ended and the ${effSide} trade is finished. We’ll wait for the next round.`,
      };
    }
  }

  if (act === "ENTER") {
    if (!hasOpenPos) {
      return {
        pill: [`Submitting ${effSide}`, "info"],
        headline: `We tried to buy ${effSide}. We’re waiting to see whether a seller matched our price.`,
      };
    }
    return {
      pill: [`Entered ${effSide}`, "good"],
      headline: `We bought ${effSide} with practice money. We can wait for the result without paying a selling fee.`,
    };
  }
  if (act === "EXIT") {
    if (hasOpenPos) {
      if (hasPendingExit) {
        return {
          pill: [`Exiting ${effSide}`, "info"],
          headline: `A buyer offered a good price. We’re checking whether we could sell ${effSide} early.`,
        };
      }
      return {
        pill: [`Holding ${effSide}`, "good"],
        headline: `The early sale didn’t go through. We still have our ${effSide} contracts.`,
      };
    }
    return {
      pill: [`Cashed Out ${effSide}`, "good"],
      headline: `We sold ${effSide} early. After fees, the buyer offered more than we expected to earn by waiting.`,
    };
  }
  if (act === "HOLD") {
    if (!hasOpenPos && (hasPendingEntry || reason.includes("pending_order_reconciliation"))) {
      return {
        pill: ["Order Pending", "info"],
        headline: `We’re waiting to see if the practice ${effSide} purchase went through.`,
      };
    }
    if (!hasOpenPos && acct && Number(acct.open_episodes_count || 0) === 0 && Number(acct.closed_episodes_count || 0) > 0) {
      return {
        pill: [`Settled ${effSide}`, "good"],
        headline: `The round ended and the ${effSide} trade is finished. We’ll wait for the next round.`,
      };
    }
    return {
      pill: [`Holding ${effSide}`, "good"],
      headline: `Holding open ${effSide} contracts. We’ll wait for the result unless a buyer offers more.`,
    };
  }

  const minAsk = pol && pol.min_entry_ask ? `$${pol.min_entry_ask}` : "$0.5500";
  const maxAsk = pol && pol.max_entry_ask ? `$${pol.max_entry_ask}` : "$0.9850";
  const map = {
    holding_cash_safety_gate: "Practice trading is paused for this recipe.",
    fee_multiplier_not_loaded: "Confirming Kalshi's official fee rate before considering any trade.",
    scheduled_macro_release_blackout: "We’re skipping this round while major US economic news comes out.",
    macro_blackout_window: "We’re skipping this round while major US economic news comes out.",
    single_entry_per_window_baseline_limit: "We already tried to buy once. We’ll wait for the next round.",
    max_entries_per_window_reached: "We already tried to buy once. We’ll wait for the next round.",
    active_order_already_pending: "We’re still checking an order for this round.",
    reentry_cooldown_active: "We’re taking a break after selling earlier this round.",
    reentry_blocked_unchanged_signal: "The price hasn’t changed since we sold.",
    rest_fallback_book_ineligible_for_ws_only_policy: "We need a live price from Kalshi. The direct connection (WebSocket) is catching up.",
    stale_orderbook_age: "The last price is over 1.5 seconds old. We’re waiting for the next live price (WebSocket).",
    stale_or_non_ws_orderbook: "Waiting for a new live price from Kalshi.",
    slow_poll_stale_risk: "The price arrived too late to use. We’ll check again.",
    unusable_or_crossed_book: "The buy and sell prices are missing or disagree. We’ll wait for a clear price.",
    unusable_or_gapped_orderbook: "The buy and sell prices are missing or disagree. We’ll wait for a clear price.",
    brti_fair_value_unavailable: reason.includes("strike")
      ? "We can’t verify the starting price, so we’re skipping this round."
      : "We need a current Bitcoin price for every second. Some prices are late or missing.",
    missing_or_stale_brti: "Waiting for the next official Bitcoin price.",
    missing_5s_brti_jump_shock_reference: "We need five seconds of prices in a row.",
    unverified_brti_trailing_avg60: "Checking that we have a price for every second of the last minute.",
    missing_locked_brti_slots: "We missed a price in the last minute, so we’re skipping this round.",
    insufficient_brti_window: "We need one full minute of Bitcoin prices.",
    brti_jump_shock_circuit_breaker: "Bitcoin jumped in the last five seconds. We’re waiting for it to settle down.",
    recent_5s_brti_jump_shock: "Bitcoin jumped in the last five seconds. We’re waiting for it to settle down.",
    waiting_for_late_window: "This recipe waits until the last minute of each round to look for a trade.",
    waiting_for_theta_zone: "We need 15 prices in the last minute and between 2.5 and 46 seconds left.",
    outside_entry_time_window: "This recipe can buy only when 2.5 to 46 seconds remain.",
    locked_ticks_outside_band: "We can buy once 15 to 57 prices are locked into the final average.",
    insufficient_locked_settlement_ticks: "The last minute has started. We need more prices before we can buy.",
    insufficient_time_remaining_before_close_cutoff: "The round is almost over. There’s too little time to buy.",
    too_close_to_settlement_close: "The round is almost over. There’s too little time to buy.",
    projected_gap_below_min: "Our estimate is within $5 of the price to beat (the strike). That’s too close to call.",
    required_flip_move_below_min: "A move of less than $50 could change the winner. We’re skipping this chance.",
    no_ask_liquidity: "We couldn’t find a seller for our prediction.",
    no_bid_liquidity: "There are no buyers right now.",
    entry_worst_fill_above_cap: `Buying all 100 would cost more per contract than our ${maxAsk} pre-fee price cap.`,
    entry_ask_outside_selective_band: `The seller’s price is outside our ${minAsk}–${maxAsk} range.`,
    ask_outside_fair_value_band: `We buy only at prices from ${minAsk} to ${maxAsk}.`,
    outside_selective_price_band: `We buy only at prices from ${minAsk} to ${maxAsk}.`,
    spread_exceeds_max: "The buyer’s and seller’s prices are too far apart.",
    insufficient_brti_fair_value_edge: "The price is too high. We look for a discount of at least 0.4¢ per contract after fees.",
    insufficient_fair_value_edge: "We don’t see a clear discount after fees.",
    insufficient_ask_depth: "There are fewer than 100 contracts available at our price.",
    insufficient_available_paper_cash: "We need more practice money available before we can buy.",
    insufficient_available_cash: "We need more practice money available before we can buy.",
  };
  for (const [key, plain] of Object.entries(map)) {
    if (reason.includes(key)) {
      const inFinalMin = secToClose !== null && secToClose !== undefined && secToClose > 0 && secToClose <= 60;
      return {
        pill: [inFinalMin ? "Checking Odds" : "Waiting", inFinalMin ? "warn" : "info"],
        headline: plain,
      };
    }
  }
  if (!reason) {
    return {
      pill: ["Watching", "info"],
      headline: "We’re looking for a good price in the last minute of the round.",
    };
  }
  return {
    pill: ["Waiting", "info"],
    headline: `Passing right now (${reason.replace(/_/g, " ")}).`,
  };
}

async function refresh() {
  try {
    const res = await fetch("/api/status", { cache: "no-store", credentials: "same-origin" });
    if (res.status === 401) {
      window.location.assign("/login");
      return;
    }
    const d = await res.json();
    const m = d.measured;
    const c = m.collector;
    const mk = m.active_market;
    const bk = m.latest_book;
    const brti = m.latest_brti;
    const ws = d.unavailable_or_pending.authenticated_websocket;
    const brtiStream = d.unavailable_or_pending.brti_stream || {};
    const wsConnected = Boolean(ws && ws.enabled && ws.state === "connected");
    const brtiLive = Boolean(brtiStream.available);

    document.getElementById("clock-line").textContent =
      `Updated ${new Date(d.timestamps.now_local).toLocaleString("en-US", { timeZone: d.config.display_timezone, month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit", timeZoneName: "short" })}`;

    const badges = [
      `<span class="badge info">Bitcoin · 15 min</span>`,
      `<span class="badge good">Practice money</span>`,
      `<span class="badge ${c.running ? "good" : "warn"}">Price checks ${c.running ? "on" : "off"}</span>`,
      `<span class="badge ${wsConnected && brtiLive ? "good" : "warn"}">Live prices ${wsConnected && brtiLive ? "on" : "delayed"}</span>`,
    ];
    document.getElementById("status-badges").innerHTML = badges.join("");

    const srcTag = document.getElementById("active-source-tag");
    if (srcTag) {
      const bookSrc = bk && bk.source_mode ? String(bk.source_mode) : "none";
      const bookAge = bk && bk.age_seconds !== null && bk.age_seconds !== undefined ? ` ${Number(bk.age_seconds).toFixed(1)}s` : "";
      srcTag.textContent = `BOOK: ${bookSrc.toUpperCase()}${bookAge} | BRTI: ${brtiLive ? "LIVE" : "IDLE/STALE"}`;
    }

    let brtiSpotText = "--";
    let brtiAvgText = "--";
    let brtiGapText = "--";
    let brtiGapCls = "";
    if (brti && brti.value !== null && brti.value !== undefined) {
      const agePart = brti.age_seconds !== null && brti.age_seconds !== undefined ? ` (${Number(brti.age_seconds).toFixed(1)}s ago)` : "";
      brtiSpotText = `$${Number(brti.value).toFixed(2)}${agePart}`;
      if (brti.avg_60s_value !== null && brti.avg_60s_value !== undefined) {
        const winPart = brti.avg_60s_window_size !== null && brti.avg_60s_window_size !== undefined ? ` (${brti.avg_60s_window_size}s win)` : "";
        brtiAvgText = `$${Number(brti.avg_60s_value).toFixed(2)}${winPart}`;
      }
      if (brti.vs_strike_dollars !== null && brti.vs_strike_dollars !== undefined) {
        const diff = Number(brti.vs_strike_dollars);
        const sign = diff >= 0 ? "+" : "-";
        const pct = brti.vs_strike_pct !== null && brti.vs_strike_pct !== undefined ? ` (${diff >= 0 ? "+" : ""}${Number(brti.vs_strike_pct).toFixed(3)}%)` : "";
        const itm = brti.currently_in_the_money ? ` -> ${brti.currently_in_the_money} ITM` : "";
        brtiGapText = `${sign}$${Math.abs(diff).toFixed(2)}${pct}${itm}`;
        brtiGapCls = brti.currently_in_the_money === "YES" ? "ok" : "warn-text";
      }
    }

    document.getElementById("active-market-kv").innerHTML = kvHtml([
      ["Round ID", mk ? mk.ticker : "No open window"],
      ["Price to beat", mk && mk.floor_strike !== null ? "$" + Number(mk.floor_strike).toFixed(2) : "--"],
      ["Bitcoin price now", brtiSpotText],
      ["Average over 60 seconds", brtiAvgText],
      ["Distance from starting price", brtiGapText, brtiGapCls],
      ["How prices are compared and rounded", mk ? `${mk.strike_type || "--"} (round ${mk.round_digits || "2"})` : "--"],
      ["Round starts (Pacific)", mk ? mk.open_time_local : "--"],
      ["Round ends (Pacific)", mk ? mk.close_time_local : "--"],
      ["Time left", mk && mk.seconds_to_close !== null ? mk.seconds_to_close.toFixed(1) + "s" : "--"],
      ["Up or tied · buyer / seller", bk ? `${fmt(bk.yes.bid_dollars)} (${fmt(bk.yes.bid_size_contracts)}) / ${fmt(bk.yes.ask_dollars)} (${fmt(bk.yes.ask_size_contracts)})` : "--"],
      ["Down · buyer / seller", bk ? `${fmt(bk.no.bid_dollars)} (${fmt(bk.no.bid_size_contracts)}) / ${fmt(bk.no.ask_dollars)} (${fmt(bk.no.ask_size_contracts)})` : "--"],
      ["Gap between YES prices", bk ? fmt(bk.yes.spread_dollars) : "--"],
      ["Contracts buyers want (YES / NO)", bk ? `${fmt(bk.yes.bid_depth_contracts)} / ${fmt(bk.no.bid_depth_contracts)}` : "--"],
      ["Prices overlap / data missing", bk ? `${bk.crossed_book} / ${bk.degraded_gap_detected}` : "--"],
    ]);

    document.getElementById("health-kv").innerHTML = kvHtml([
      ["Price checks since restart", c.polls_completed],
      ["Price lists saved (since restart / total)", `${c.valid_books_session} / ${m.storage.valid_books_total}`],
      ["Last price check (Pacific)", c.last_poll_completed_local],
      ["Time since last check", c.last_poll_age_seconds !== null ? c.last_poll_age_seconds.toFixed(1) + "s" : "--"],
      ["Typical / longest price delay", `${fmt(m.storage.recent_200_book_latency_ms_median)} ms / ${fmt(m.storage.recent_200_book_latency_ms_max)} ms`],
      ["Live connection and updates", ws ? `${ws.state} (${fmt(ws.messages_received, 0)} msgs)` : "--", wsConnected ? "ok" : "warn-text"],
      ["Time recorded by Kalshi", wsConnected ? "Shown on live updates only" : "Waiting for a live connection", wsConnected ? "ok" : "warn-text"],
      ["Different trades recorded", m.storage.public_trades_total],
      ["Bitcoin prices recorded", m.storage.brti_observations_total],
      ["Errors since restart / all warnings and errors", `${c.errors_session} / ${m.storage.health_warnings_and_errors_total}`],
    ]);

    const limHeading = document.getElementById("limitations-heading");
    if (limHeading) {
      limHeading.textContent = wsConnected
        ? "How we check live prices"
        : "What we miss while live prices are offline";
    }

    document.getElementById("limitations-list").innerHTML =
      d.limitations.map((item) => `<li>${escapeHtml(item)}</li>`).join("");

    const fr = d.hypothetical_arithmetic.latest_100_contract_friction;
    if (!fr || (!fr.yes && !fr.no)) {
      document.getElementById("friction-table-wrap").innerHTML = `<div class="muted">Waiting for first live book observation...</div>`;
    } else {
      const rows = [fr.yes, fr.no].filter(Boolean);
      document.getElementById("friction-table-wrap").innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Side</th><th class="num">Ask</th><th class="num">Cost with fees</th>
              <th class="num">Needed for 3%</th><th class="num">+3% Bid</th>
              <th class="num">Move / Ticks</th><th class="num">Cost to sell now</th><th>Status</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map((r) => `
              <tr>
                <td>${escapeHtml(r.side.toUpperCase())}</td>
                <td class="num">${escapeHtml(fmt(r.best_ask_dollars))}</td>
                <td class="num">$${escapeHtml(fmt(r.committed_cash_C_usd))}</td>
                <td class="num">$${escapeHtml(fmt(r.required_net_proceeds_usd))}</td>
                <td class="num">${escapeHtml(fmt(r.first_qualifying_grid_bid, "UNREACHABLE"))}</td>
                <td class="num">${r.required_bid_move_dollars ? "+" + escapeHtml(r.required_bid_move_dollars) + " (" + escapeHtml(r.ticks_above_best_bid) + "t)" : "--"}</td>
                <td class="num">${r.immediate_liquidation_drag ? (Number(r.immediate_liquidation_drag) * 100).toFixed(2) + "%" : "--"}</td>
                <td>${r.eligible_for_study_entry ? '<span class="ok">ELIGIBLE</span>' : '<span class="warn-text">' + escapeHtml(r.ineligible_reasons.join(", ")) + "</span>"}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>`;
    }

    const cnt = d.statistical_counters;
    document.getElementById("counters-kv").innerHTML = kvHtml([
      ["Times we checked the rules", cnt.model_evaluations],
      ["Paper Orders Submitted", cnt.orders_submitted],
      ["Paper Fills Recorded", cnt.fills_recorded],
      ["Contracts Traded", cnt.contracts_traded],
      ["Finished trades", cnt.completed_position_episodes],
      ["Different rounds seen", cnt.distinct_markets_observed],
    ]);

    const coord = d.coordinator || {};
    const ld = coord.latest_decision;
    const acct = coord.paper_account;
    const pol = coord.policy;
    const cal = coord.calibration;
    const qg = coord.qualification_gate;
    const isFairVal = Boolean(pol && pol.require_brti_fair_value);
    const phaseTag = document.getElementById("coord-phase-tag");
    if (phaseTag) {
      phaseTag.textContent = recipeNames[coord.experiment_id] || "Waiting for recipe";
      document.getElementById("main-recipe").textContent = phaseTag.textContent;
    }
    let gateLabel = "Practice test progress";
    let gateText = "Checking earlier results…";
    let gateCls = "";
    if (isFairVal && qg) {
      if (pol.safety_gate_blocked || qg.harm_stop_triggered) {
        gateText = `SAFETY STOP (${pol.safety_gate_reason || "harm_stop"})`;
        gateCls = "bad-text";
      } else if (qg.qualified) {
        gateText = `Ready for review (${qg.episodes} trades, ${qg.distinct_utc_days}d)`;
        gateCls = "ok";
      } else {
        gateText = `Practice running (${qg.episodes} trades, ${qg.losses} losses, ${qg.distinct_utc_days}/30d)`;
        gateCls = "ok";
      }
    } else if (cal) {
      gateLabel = "Past test results";
      gateText = cal.gate_passed ? `ACTIVE SHADOW (${cal.settled_l2_markets} mkts)` : `SAFETY HOLD (${cal.gate_reason})`;
      gateCls = cal.gate_passed ? "ok" : "warn-text";
    }
    const statRow = (isFairVal && qg)
      ? [
          "Test score and impact of one more loss",
          `SM $${Number(qg.supermartingale_surplus_usd || 0).toFixed(2)} | +1L $${Number(qg.one_more_loss_surplus_usd || 0).toFixed(2)} | E=${Number(qg.e_process_value || 1).toFixed(2)}`,
        ]
      : [
          "Later test win rate / rate needed to break even",
          cal && cal.oos_hit_rate !== null
            ? `${(cal.oos_hit_rate * 100).toFixed(1)}% vs ${cal.break_even_hit_rate ? (cal.break_even_hit_rate * 100).toFixed(1) + "%" : "--"} (OOS $${cal.oos_net_pnl_usd})`
            : "--",
        ];
    const bandRow = isFairVal
      ? [
          "Price range / seconds counted / minimum discount",
          pol ? `$${pol.min_entry_ask}–$${pol.max_entry_ask} | k=${pol.min_locked_settlement_ticks}–${fmt(pol.max_locked_settlement_ticks, 57)} ticks | edge>=${(Number(pol.min_fair_value_edge || 0) * 100).toFixed(2)}%` : "--",
        ]
      : [
          "Price range / biggest allowed price swings",
          pol && pol.min_entry_ask ? `$${pol.min_entry_ask}–$${pol.max_entry_ask} / vol<=${fmt(pol.max_quote_vol_60s)}` : "Unfiltered baseline",
        ];
    const exitRow = isFairVal
      ? [
          "How to sell / order duration / when to pause",
          pol ? `${pol.exit_mode} (${String(pol.time_in_force || "ioc").toUpperCase()}) / ${fmt(pol.max_harm_losses_first_100, 3)} losses in 100` : "--",
        ]
      : [
          "Loss limit / time limit / time left to sell",
          pol ? `${pol.loss_stop_net_roi} / ${pol.max_hold_seconds}s / ${pol.close_buffer_seconds}s` : "--",
        ];
    document.getElementById("coordinator-kv").innerHTML = kvHtml([
      ["Recipe", recipeNames[coord.experiment_id] || "Waiting"],
      [gateLabel, gateText, gateCls],
      statRow,
      ["Last decision", ld ? `${ld.action}${ld.side ? " (" + ld.side.toUpperCase() + ")" : ""}` : "--"],
      ["Decision code", ld ? fmt(ld.skip_reason, "eligible") : "--"],
      ["Estimated chance / expected gain", ld ? `${fmt(ld.p_target)} / ${fmt(ld.expected_net_return)}` : "--"],
      ["Practice cash / amount available", acct ? `$${acct.cash_balance_usd} / $${acct.available_cash_usd}` : "--"],
      ["Trades still open", acct ? acct.open_episodes_count : 0],
      bandRow,
      exitRow,
    ]);

    // Populate Plain-English "At a Glance" summary cards
    const secLeft = mk && mk.seconds_to_close !== null && mk.seconds_to_close !== undefined ? Number(mk.seconds_to_close) : null;
    const allFeedsGreen = Boolean(c.running && wsConnected && brtiLive);
    setPill(
      "glance-feeds-pill",
      allFeedsGreen ? "Prices are live" : (c.running ? "Waiting for prices" : "Price checks paused"),
      allFeedsGreen ? "good" : "warn"
    );
    const feedsLead = document.getElementById("glance-feeds-lead");
    if (feedsLead) {
      feedsLead.textContent = allFeedsGreen
        ? "We check the Bitcoin price every second. The average price in the last minute decides the winner."
        : (wsConnected
            ? "Connected. Waiting for a new Bitcoin price."
            : "Checking every two seconds while the live feed reconnects.");
    }
    let plainGap = "--";
    if (brti && brti.vs_strike_dollars !== null && brti.vs_strike_dollars !== undefined) {
      const diff = Number(brti.vs_strike_dollars);
      const aheadSide = brti.currently_in_the_money || (diff >= 0 ? "YES" : "NO");
      plainGap = `${aheadSide === "YES" ? "Up or tied" : "Down"} by $${Math.abs(diff).toFixed(2)}`;
    }
    const feedsKvEl = document.getElementById("glance-feeds-kv");
    if (feedsKvEl) {
      feedsKvEl.innerHTML = kvHtml([
        ["Money in use", "Practice Only ($0 at risk)", "ok"],
        ["Round ends", mk ? `${new Date(mk.close_time_local).toLocaleTimeString("en-US", { timeZone: d.config.display_timezone, hour: "numeric", minute: "2-digit", timeZoneName: "short" })} (${fmtTimeLeft(secLeft)})` : "Waiting for the next round"],
        ["Bitcoin price now", brti && brti.value !== null && brti.value !== undefined ? `$${Number(brti.value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "--"],
        ["Price to beat", mk && mk.floor_strike !== null ? `$${Number(mk.floor_strike).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "--"],
        ["Who is ahead", plainGap, brti && brti.currently_in_the_money === "YES" ? "ok" : "warn-text"],
      ]);
    }

    const botExp = explainBotState(ld, pol, qg, secLeft, acct);
    setPill("glance-bot-pill", botExp.pill[0], botExp.pill[1]);
    const botHeadlineEl = document.getElementById("glance-bot-headline");
    if (botHeadlineEl) {
      botHeadlineEl.textContent = botExp.headline;
    }
    const lockedTicks = (secLeft !== null && secLeft <= 60 && secLeft >= 0)
      ? Math.min(60, Math.max(0, Math.floor(60 - secLeft)))
      : 0;
    const lockMeter = document.getElementById("glance-lock-meter");
    if (lockMeter) {
      lockMeter.value = lockedTicks;
    }
    const lockCount = document.getElementById("glance-lock-count");
    if (lockCount) {
      lockCount.textContent = (secLeft !== null && secLeft > 60)
        ? `Starts with 60 seconds left`
        : `${lockedTicks} of 60 seconds`;
    }
    const botKvEl = document.getElementById("glance-bot-kv");
    if (botKvEl) {
      const edgePct = ld && ld.expected_net_return !== null && ld.expected_net_return !== undefined
        ? `${(Number(ld.expected_net_return) * 100).toFixed(2)}%`
        : "--";
      const minK = pol && pol.min_locked_settlement_ticks !== undefined ? pol.min_locked_settlement_ticks : 15;
      const maxK = pol && pol.max_locked_settlement_ticks !== undefined ? fmt(pol.max_locked_settlement_ticks, 57) : 57;
      botKvEl.innerHTML = kvHtml([
        ["When to buy", `Seconds ${minK}–${maxK} of the last minute`],
        ["Price per contract", pol && pol.min_entry_ask ? `$${pol.min_entry_ask} to $${pol.max_entry_ask}` : "$0.5500 to $0.9850"],
        ["When to sell", "Wait for the result unless a buyer offers more than we expect to earn"],
        ["Expected gain after fees", edgePct],
      ]);
    }

    const startCash = (acct && acct.initial_cash_usd !== undefined)
      ? Number(acct.initial_cash_usd)
      : (isFairVal ? 2000.0 : 2500.0);
    const curCash = acct && acct.cash_balance_usd !== undefined ? Number(acct.cash_balance_usd) : startCash;
    const availCash = acct && acct.available_cash_usd !== undefined ? Number(acct.available_cash_usd) : curCash;
    const netPnl = (isFairVal && qg && qg.total_net_pnl_usd !== undefined)
      ? Number(qg.total_net_pnl_usd)
      : (curCash - startCash);
    const pnlSign = netPnl > 0 ? "+" : (netPnl < 0 ? "-" : "");
    const netPnlEl = document.getElementById("glance-net-pnl");
    if (netPnlEl) {
      netPnlEl.textContent = `${pnlSign}$${Math.abs(netPnl).toFixed(2)}`;
      netPnlEl.className = `hero-metric-value mono ${netPnl > 0 ? "ok" : (netPnl < 0 ? "bad-text" : "")}`;
    }
    const totalEps = isFairVal && qg ? Number(qg.episodes || 0) : Number(cnt.completed_position_episodes || 0);
    const lossEps = isFairVal && qg ? Number(qg.losses || 0) : 0;
    const winEps = isFairVal && qg && qg.wins !== undefined ? Number(qg.wins) : Math.max(0, totalEps - lossEps);
    const flatEps = isFairVal && qg && qg.flat !== undefined ? Number(qg.flat) : Math.max(0, totalEps - winEps - lossEps);
    const attemptsCnt = acct && acct.entry_attempts_count !== undefined ? Number(acct.entry_attempts_count) : totalEps;
    const fillsCnt = acct && acct.filled_entries_count !== undefined ? Number(acct.filled_entries_count) : totalEps;
    const unfilledCnt = acct && acct.unfilled_attempts_count !== undefined ? Number(acct.unfilled_attempts_count) : 0;
    const pendingCnt = acct && acct.pending_entries_count !== undefined ? Number(acct.pending_entries_count) : 0;
    const attemptsText = pendingCnt > 0
      ? `${attemptsCnt} (${fillsCnt} bought / ${unfilledCnt} missed / ${pendingCnt} pending)`
      : `${attemptsCnt} (${fillsCnt} bought / ${unfilledCnt} missed)`;
    const hasObsWin = qg && qg.avg_win_usd !== null && qg.avg_win_usd !== undefined;
    const hasObsLoss = qg && qg.avg_loss_usd !== null && qg.avg_loss_usd !== undefined;
    const avgWStr = hasObsWin ? `+$${Number(qg.avg_win_usd).toFixed(2)}` : "--";
    const avgLStr = hasObsLoss ? `-$${Number(qg.avg_loss_usd).toFixed(2)}` : "--";
    const beWinStr = hasObsWin && hasObsLoss && (Number(qg.avg_win_usd) + Number(qg.avg_loss_usd)) > 0
      ? ` (break even at ${(100 * (Number(qg.avg_loss_usd) / (Number(qg.avg_win_usd) + Number(qg.avg_loss_usd)))).toFixed(1)}%)`
      : "";
    const maxDdStr = qg && qg.max_drawdown_usd !== undefined ? `$${Number(qg.max_drawdown_usd).toFixed(2)}` : "$0.00";
    const scoreKvEl = document.getElementById("glance-scorecard-kv");
    if (scoreKvEl) {
      scoreKvEl.innerHTML = kvHtml([
        ["Starting cash", `$${startCash.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`],
        ["Cash now", `$${curCash.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`],
        ["Available to spend", `$${availCash.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`],
        ["Attempts to buy", attemptsText],
        ["Finished trades", isFairVal && qg ? `${totalEps} (${winEps} won / ${lossEps} lost / ${flatEps} tied)` : `${totalEps} completed`],
        ["Average win / loss and biggest drop", totalEps > 0 ? `${avgWStr} / ${avgLStr}${beWinStr} · drop ${maxDdStr}` : `-- · drop ${maxDdStr}`],
        ["Trades still open", acct ? String(acct.open_episodes_count || 0) : "0"],
      ]);
    }

    const daysDone = isFairVal && qg ? Number(qg.distinct_utc_days || 0) : 0;
    const first100Losses = isFairVal && qg ? Number(qg.first_100_losses !== undefined ? qg.first_100_losses : (qg.losses || 0)) : 0;
    const brakeMax = pol && pol.max_harm_losses_first_100 ? Number(pol.max_harm_losses_first_100) : 3;
    const brakeTripped = Boolean((pol && pol.safety_gate_blocked) || (qg && qg.harm_stop_triggered));
    const isQualified = Boolean(isFairVal && qg && qg.qualified && !brakeTripped);
    setPill(
      "glance-proof-pill",
      brakeTripped ? "Paused" : (isQualified ? "Ready for Review" : "Testing"),
      brakeTripped ? "bad" : (isQualified ? "good" : "info")
    );
    const proofLead = document.getElementById("glance-proof-lead");
    if (proofLead) {
      proofLead.textContent = brakeTripped
        ? "The safety brake stopped new practice trades because losses hit the early limit."
        : (isQualified
            ? "This recipe passed the 30-day practice checks. Review the results. Trading stays in practice mode."
            : "We count days with finished trades. We want to see if gains last after fees.");
    }
    const daysMeter = document.getElementById("glance-days-meter");
    if (daysMeter) daysMeter.value = Math.min(30, Math.max(0, daysDone));
    const daysCount = document.getElementById("glance-days-count");
    if (daysCount) daysCount.textContent = `${daysDone} / 30 days`;

    const brakeMeter = document.getElementById("glance-brake-meter");
    if (brakeMeter) {
      brakeMeter.max = brakeMax;
      brakeMeter.value = Math.min(brakeMax, Math.max(0, first100Losses));
    }
    const brakeCount = document.getElementById("glance-brake-count");
    if (brakeCount) brakeCount.textContent = `${first100Losses} / ${brakeMax} losses`;

    const proofKvEl = document.getElementById("glance-proof-kv");
    if (proofKvEl) {
      const dayShare = qg && qg.max_single_day_share !== undefined ? qg.max_single_day_share : undefined;
      proofKvEl.innerHTML = kvHtml([
        ["Stop after early losses", brakeTripped ? "Paused" : "On", brakeTripped ? "bad-text" : "ok"],
        ["Can this spend real money?", "No", "ok"],
        ["Busiest day (Single-Day Trade Share)", qg && totalEps > 0 && dayShare !== undefined ? `${(Number(dayShare) * 100).toFixed(1)}% (needs <= 20%)` : "Each day should account for 20% or less of all trades"],
      ]);
    }

    const h = d.historical_provenance;
    const p = d.parquet_analytics;
    const hSum = h && h.summary ? h.summary : null;
    document.getElementById("historical-kv").innerHTML = kvHtml([
      ["Saved files checked", h ? `${h.files_verified} (${h.manifest_verified ? "OK" : "FAIL"})` : "Not imported"],
      ["Finished rounds in the archive", hSum ? hSum.total_unique_settled_records : 0],
      ["April–November records / missing times", hSum ? `${hSum.study_rows} / ${hSum.missing_grid_slots} across ${hSum.gap_runs} gaps` : "--"],
      ["Unusual records", hSum ? JSON.stringify(hSum.anomaly_counts) : "--"],
      ["One-minute price summaries", m.storage.minute_candles_descriptive_total + " (history only)"],
      ["Older Coinbase records left out", hSum ? hSum.excluded_legacy_coinbase_rows : 0],
      ["Finished rounds recorded live", m.storage.markets_live_settled],
      ["Storage and analysis tools", p ? `pyarrow=${p.pyarrow_available}, duckdb=${p.duckdb_available}, finalized=${p.finalized_market_partitions || 0}` : "--"],
    ]);

    const trades = m.recent_trades || [];
    document.getElementById("trades-wrap").innerHTML = trades.length ? `
      <table>
        <thead><tr><th>Time (PT)</th><th>Round</th><th>Side</th><th class="num">YES</th><th class="num">Contracts</th></tr></thead>
        <tbody>${trades.slice(0, 8).map((t) => `
          <tr>
            <td>${escapeHtml(fmt(t.created_time_local))}</td>
            <td>${escapeHtml(t.ticker.replace("KXBTC15M-", ""))}</td>
            <td>${escapeHtml(fmt(t.taker_side))}</td>
            <td class="num">${escapeHtml(t.yes_price_dollars)}</td>
            <td class="num">${escapeHtml(t.count_fp)}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No public trades recorded yet.</div>`;

    const settled = m.recent_settled_markets || [];
    document.getElementById("settled-wrap").innerHTML = settled.length ? `
      <table>
        <thead><tr><th>Round</th><th>Close (PT)</th><th class="num">Price to beat</th><th class="num">Final price</th><th>Result</th></tr></thead>
        <tbody>${settled.slice(0, 8).map((s) => `
          <tr>
            <td>${escapeHtml(s.ticker.replace("KXBTC15M-", ""))}</td>
            <td>${escapeHtml(fmt(s.close_time_local))}</td>
            <td class="num">${escapeHtml(fmt(s.floor_strike_text))}</td>
            <td class="num">${escapeHtml(fmt(s.expiration_value_text))}</td>
            <td>${escapeHtml(s.result.toUpperCase())}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No settled records yet.</div>`;

    const events = m.recent_health_events || [];
    document.getElementById("events-wrap").innerHTML = events.length ? `
      <table>
        <thead><tr><th>Time (PT)</th><th>Severity</th><th>Type</th><th>Message</th></tr></thead>
        <tbody>${events.slice(0, 8).map((e) => `
          <tr>
            <td>${escapeHtml(fmt(e.created_at_local))}</td>
            <td>${escapeHtml(e.severity)}</td>
            <td>${escapeHtml(e.event_type)}</td>
            <td>${escapeHtml(e.message)}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No events recorded yet.</div>`;
  } catch (err) {
    document.getElementById("clock-line").textContent = "Error loading /api/status: " + err;
  }
}

refresh();
setInterval(refresh, 3000);

async function refreshReplay() {
  try {
    const res = await fetch("/api/replay-summary", { cache: "no-store", credentials: "same-origin" });
    if (res.status === 401) {
      return;
    }
    const r = await res.json();
    const protos = r.protocols || [];
    const el = document.getElementById("replay-wrap");
    if (!protos.length || r.settled_l2_markets_available === 0) {
      el.innerHTML = `<div class="muted">Waiting for full price records from finished rounds. We have ${escapeHtml(r.settled_l2_markets_available || 0)} so far.</div>`;
      return;
    }
    el.innerHTML = `
      <div class="muted note-sub">Finished rounds: ${escapeHtml(r.settled_l2_markets_available)} | Skipping all trades: $0.0000</div>
      <table>
        <thead>
          <tr>
            <th>Order delay</th><th class="num">Trades</th><th class="num">Earned 3%</th>
            <th class="num">Stops</th><th class="num">Time ran out</th>
            <th class="num">Profit after fees</th><th class="num">Fees</th>
          </tr>
        </thead>
        <tbody>
          ${protos.map((p) => `
            <tr>
              <td>${escapeHtml(recipeNames[p.protocol] || p.protocol)}</td>
              <td class="num">${escapeHtml(p.completed_trades)}</td>
              <td class="num">${escapeHtml(p.target_hits)} (${p.target_hit_rate !== null ? (p.target_hit_rate * 100).toFixed(1) + "%" : "--"})</td>
              <td class="num">${escapeHtml(p.loss_stops)}</td>
              <td class="num">${escapeHtml(p.time_deadlines)}</td>
              <td class="num">$${escapeHtml(p.total_net_pnl_usd)}</td>
              <td class="num">$${escapeHtml(p.total_fees_usd)}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>`;
  } catch (err) {
    document.getElementById("replay-wrap").innerHTML = `<div class="muted">Replay error: ${escapeHtml(err)}</div>`;
  }
}

refreshReplay();
setInterval(refreshReplay, 30000);

function pnlClass(valStr) {
  const n = Number(valStr);
  if (Number.isNaN(n) || n === 0) return "";
  return n > 0 ? "ok" : "bad-text";
}

function fmtCell(splitObj) {
  if (!splitObj || splitObj.completed_trades === 0) {
    return "No trades";
  }
  const hr = splitObj.target_hit_rate !== null ? (splitObj.target_hit_rate * 100).toFixed(1) + "%" : "--";
  const pnl = Number(splitObj.total_net_pnl_usd);
  const sign = pnl > 0 ? "+" : "";
  const wins = (100 * splitObj.realized_win_rate).toFixed(1);
  return `${sign}$${pnl.toFixed(2)} · ${splitObj.completed_trades} trades · ${wins}% profitable · ${hr} hit 3%`;
}

async function refreshWalkForward() {
  try {
    const res = await fetch("/api/walk-forward", { cache: "no-store", credentials: "same-origin" });
    if (res.status === 401) {
      return;
    }
    const wf = await res.json();
    const wfEl = document.getElementById("walk-forward-wrap");
    const zdEl = document.getElementById("zone-diag-wrap");
    if (!wf.total_settled_l2_markets) {
      wfEl.innerHTML = `<div class="muted">Waiting for finished rounds…</div>`;
      zdEl.innerHTML = `<div class="muted">Waiting for finished rounds…</div>`;
      return;
    }
    const g = wf.shadow_activation_gate || {};
    const sp = wf.splits || {};
    const pEntries = Object.entries(wf.policies || {});

    wfEl.innerHTML = `
      <div class="muted note-sub">
        The first 60% of rounds set the baseline. The next 20% and newest 20% make up the last 40%.
        Each cell shows profit after fees, finished trades, how often they made money and how often they earned 3%.
        The extra buyer test for “${escapeHtml(recipeNames[g.candidate_policy_id] || "More buyers needed")}”
        <span class="${g.passed ? "ok" : "warn-text"}">${g.passed ? "passed" : "has not passed"}</span>.
        ${wf.stale ? "Waiting for updated results." : ""}
      </div>
      <table>
        <thead>
          <tr>
            <th>Recipe (simulated orders)</th>
            <th class="num">First 60%</th>
            <th class="num">Newest 20%</th>
            <th class="num">Last 40%</th>
            <th class="num">All (${escapeHtml(wf.total_settled_l2_markets)})</th>
          </tr>
        </thead>
        <tbody>
          ${pEntries.map(([_id, p]) => {
            const tr = p.train && p.train["250ms"];
            const ho = p.holdout && p.holdout["250ms"];
            const oos = p.oos_combined && p.oos_combined["250ms"];
            const all = p.all && p.all["250ms"];
            return `
              <tr>
                <td>${escapeHtml(recipeNames[_id] || p.label)}</td>
                <td class="num ${tr ? pnlClass(tr.total_net_pnl_usd) : ""}">${escapeHtml(fmtCell(tr))}</td>
                <td class="num ${ho ? pnlClass(ho.total_net_pnl_usd) : ""}">${escapeHtml(fmtCell(ho))}</td>
                <td class="num ${oos ? pnlClass(oos.total_net_pnl_usd) : ""}">${escapeHtml(fmtCell(oos))}</td>
                <td class="num ${all ? pnlClass(all.total_net_pnl_usd) : ""}">${escapeHtml(fmtCell(all))}</td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;

    const zones = wf.zone_diagnostics || [];
    zdEl.innerHTML = `
      <div class="muted note-sub">How often each group earned at least 3% after fees.</div>
      <table>
        <thead>
          <tr>
            <th>Starting price</th>
            <th class="num">Trades</th>
            <th class="num">Earned 3%</th>
            <th class="num">Stops</th>
            <th class="num">Fees Paid</th>
            <th class="num">Profit after fees</th>
          </tr>
        </thead>
        <tbody>
          ${zones.map((z) => {
            const s = z.summary_250ms || {};
            const hr = s.target_hit_rate !== null && s.target_hit_rate !== undefined ? (s.target_hit_rate * 100).toFixed(1) + "%" : "--";
            return `
              <tr>
                <td>${escapeHtml(recipeNames[z.zone_id] || z.label)}</td>
                <td class="num">${escapeHtml(fmt(s.completed_trades, 0))}</td>
                <td class="num">${escapeHtml(fmt(s.target_hits, 0))} (${escapeHtml(hr)})</td>
                <td class="num">${escapeHtml(fmt(s.loss_stops, 0))}</td>
                <td class="num">$${escapeHtml(fmt(s.total_fees_usd, "0.00"))}</td>
                <td class="num ${pnlClass(s.total_net_pnl_usd)}">$${escapeHtml(fmt(s.total_net_pnl_usd, "0.00"))}</td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;
  } catch (err) {
    document.getElementById("walk-forward-wrap").innerHTML = `<div class="muted">Walk-forward error: ${escapeHtml(err)}</div>`;
  }
}

refreshWalkForward();
setInterval(refreshWalkForward, 30000);
