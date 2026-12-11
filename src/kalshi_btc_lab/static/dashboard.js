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
      `Local (${d.config.display_timezone}): ${fmt(d.timestamps.now_local)}  |  UTC: ${fmt(d.timestamps.now_utc)}`;

    const badges = [
      `<span class="badge info">SERIES: ${escapeHtml(d.config.series_ticker)} ONLY</span>`,
      `<span class="badge good">MODE: ${escapeHtml(d.config.execution_mode.toUpperCase())}</span>`,
      `<span class="badge ${c.running ? "good" : "warn"}">REST POLLER: ${c.running ? "RUNNING" : "IDLE"}</span>`,
      `<span class="badge ${wsConnected && brtiLive ? "good" : "warn"}">AUTH WS / BRTI: ${escapeHtml(ws.state.toUpperCase())}${wsConnected && !brtiLive ? " (BRTI STALE)" : ""}</span>`,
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
      ["Active Ticker", mk ? mk.ticker : "No open window"],
      ["Official Strike", mk && mk.floor_strike !== null ? "$" + Number(mk.floor_strike).toFixed(2) : "--"],
      ["Live CF BRTI Spot", brtiSpotText],
      ["BRTI 60s Settlement Avg", brtiAvgText],
      ["BRTI vs Strike Gap", brtiGapText, brtiGapCls],
      ["Comparator / Precision", mk ? `${mk.strike_type || "--"} (round ${mk.round_digits || "2"})` : "--"],
      ["Window Open (PT)", mk ? mk.open_time_local : "--"],
      ["Window Close (PT)", mk ? mk.close_time_local : "--"],
      ["Seconds to Close", mk && mk.seconds_to_close !== null ? mk.seconds_to_close.toFixed(1) + "s" : "--"],
      ["YES Bid / Ask", bk ? `${fmt(bk.yes.bid_dollars)} (${fmt(bk.yes.bid_size_contracts)}) / ${fmt(bk.yes.ask_dollars)} (${fmt(bk.yes.ask_size_contracts)})` : "--"],
      ["NO Bid / Ask", bk ? `${fmt(bk.no.bid_dollars)} (${fmt(bk.no.bid_size_contracts)}) / ${fmt(bk.no.ask_dollars)} (${fmt(bk.no.ask_size_contracts)})` : "--"],
      ["YES Spread", bk ? fmt(bk.yes.spread_dollars) : "--"],
      ["Total Bid Depth (YES / NO)", bk ? `${fmt(bk.yes.bid_depth_contracts)} / ${fmt(bk.no.bid_depth_contracts)}` : "--"],
      ["Crossed / Gap Flag", bk ? `${bk.crossed_book} / ${bk.degraded_gap_detected}` : "--"],
    ]);

    document.getElementById("health-kv").innerHTML = kvHtml([
      ["Polls (session)", c.polls_completed],
      ["Valid Books (session / total)", `${c.valid_books_session} / ${m.storage.valid_books_total}`],
      ["Last Receipt (PT)", c.last_poll_completed_local],
      ["Last Poll Age", c.last_poll_age_seconds !== null ? c.last_poll_age_seconds.toFixed(1) + "s" : "--"],
      ["Median / Max Book Latency", `${fmt(m.storage.recent_200_book_latency_ms_median)} ms / ${fmt(m.storage.recent_200_book_latency_ms_max)} ms`],
      ["WebSocket Stream / Msgs", ws ? `${ws.state} (${fmt(ws.messages_received, 0)} msgs)` : "--", wsConnected ? "ok" : "warn-text"],
      ["Exchange Quote Timestamp", wsConnected ? "Active via Auth WS (ms); absent on REST" : "Unavailable over public REST", wsConnected ? "ok" : "warn-text"],
      ["Deduplicated Public Trades", m.storage.public_trades_total],
      ["BRTI Observations", m.storage.brti_observations_total],
      ["Errors (session / health total)", `${c.errors_session} / ${m.storage.health_warnings_and_errors_total}`],
    ]);

    const limHeading = document.getElementById("limitations-heading");
    if (limHeading) {
      limHeading.textContent = wsConnected
        ? "Hybrid Collection Notes (Auth WS L2/Trades/BRTI + 2s REST Audit Active):"
        : "REST Polling Limitations (Not Authenticated L2/BRTI Stream):";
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
              <th>Side</th><th class="num">Ask</th><th class="num">Cost C</th>
              <th class="num">1.03*C</th><th class="num">+3% Bid</th>
              <th class="num">Move / Ticks</th><th class="num">Immed Drag</th><th>Status</th>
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
      ["Model Evaluations", cnt.model_evaluations],
      ["Paper Orders Submitted", cnt.orders_submitted],
      ["Paper Fills Recorded", cnt.fills_recorded],
      ["Contracts Traded", cnt.contracts_traded],
      ["Completed Position Episodes", cnt.completed_position_episodes],
      ["Distinct Live Markets Observed", cnt.distinct_markets_observed],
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
      phaseTag.textContent = isFairVal ? "PHASE D FAIR-VALUE" : "PHASE C SELECTIVE";
    }
    let gateLabel = "Forward Qualification Gate";
    let gateText = "Calibrating...";
    let gateCls = "";
    if (isFairVal && qg) {
      if (pol.safety_gate_blocked || qg.harm_stop_triggered) {
        gateText = `SAFETY STOP (${pol.safety_gate_reason || "harm_stop"})`;
        gateCls = "bad-text";
      } else if (qg.qualified) {
        gateText = `QUALIFIED FOR MANUAL REVIEW (${qg.episodes} eps, ${qg.distinct_utc_days}d)`;
        gateCls = "ok";
      } else {
        gateText = `ACTIVE FORWARD SHADOW (${qg.episodes} eps, ${qg.losses} losses, ${qg.distinct_utc_days}/30d)`;
        gateCls = "ok";
      }
    } else if (cal) {
      gateLabel = "Walk-Forward Gate";
      gateText = cal.gate_passed ? `ACTIVE SHADOW (${cal.settled_l2_markets} mkts)` : `SAFETY HOLD (${cal.gate_reason})`;
      gateCls = cal.gate_passed ? "ok" : "warn-text";
    }
    const statRow = (isFairVal && qg)
      ? [
          "Forward Surplus / +1-Loss Test",
          `SM $${Number(qg.supermartingale_surplus_usd || 0).toFixed(2)} | +1L $${Number(qg.one_more_loss_surplus_usd || 0).toFixed(2)} | E=${Number(qg.e_process_value || 1).toFixed(2)}`,
        ]
      : [
          "OOS Hit Rate vs Break-Even",
          cal && cal.oos_hit_rate !== null
            ? `${(cal.oos_hit_rate * 100).toFixed(1)}% vs ${cal.break_even_hit_rate ? (cal.break_even_hit_rate * 100).toFixed(1) + "%" : "--"} (OOS $${cal.oos_net_pnl_usd})`
            : "--",
        ];
    const bandRow = isFairVal
      ? [
          "Ask Cap / Locked Ticks / Edge",
          pol ? `$${pol.min_entry_ask}–$${pol.max_entry_ask} | k=${pol.min_locked_settlement_ticks}–${fmt(pol.max_locked_settlement_ticks, 57)} ticks | edge>=${(Number(pol.min_fair_value_edge || 0) * 100).toFixed(2)}%` : "--",
        ]
      : [
          "Selective Band / Max Vol60",
          pol && pol.min_entry_ask ? `$${pol.min_entry_ask}–$${pol.max_entry_ask} / vol<=${fmt(pol.max_quote_vol_60s)}` : "Unfiltered baseline",
        ];
    const exitRow = isFairVal
      ? [
          "Exit Mode / TIF / Harm Stop",
          pol ? `${pol.exit_mode} (${String(pol.time_in_force || "ioc").toUpperCase()}) / ${fmt(pol.max_harm_losses_first_100, 3)} losses in 100` : "--",
        ]
      : [
          "Loss Stop / Max Hold / Buffer",
          pol ? `${pol.loss_stop_net_roi} / ${pol.max_hold_seconds}s / ${pol.close_buffer_seconds}s` : "--",
        ];
    document.getElementById("coordinator-kv").innerHTML = kvHtml([
      ["Experiment / Version", coord.experiment_id ? `${coord.experiment_id} (${coord.coordinator_version})` : "--"],
      [gateLabel, gateText, gateCls],
      statRow,
      ["Latest Action / Side", ld ? `${ld.action}${ld.side ? " (" + ld.side.toUpperCase() + ")" : ""}` : "--"],
      ["Reason / Skip Gate", ld ? fmt(ld.skip_reason, "eligible") : "--"],
      ["Lower Prob / Cons. Edge", ld ? `${fmt(ld.p_target)} / ${fmt(ld.expected_net_return)}` : "--"],
      ["Paper Cash / Available", acct ? `$${acct.cash_balance_usd} / $${acct.available_cash_usd}` : "--"],
      ["Open Paper Episodes", acct ? acct.open_episodes_count : 0],
      bandRow,
      exitRow,
    ]);

    const h = d.historical_provenance;
    const p = d.parquet_analytics;
    const hSum = h && h.summary ? h.summary : null;
    document.getElementById("historical-kv").innerHTML = kvHtml([
      ["Manifest Files Verified", h ? `${h.files_verified} (${h.manifest_verified ? "OK" : "FAIL"})` : "Not imported"],
      ["Historical Settled Markets", hSum ? hSum.total_unique_settled_records : 0],
      ["Apr-Nov Study / Missing Slots", hSum ? `${hSum.study_rows} / ${hSum.missing_grid_slots} across ${hSum.gap_runs} gaps` : "--"],
      ["Flagged Anomalies", hSum ? JSON.stringify(hSum.anomaly_counts) : "--"],
      ["Descriptive Minute Candles", m.storage.minute_candles_descriptive_total + " (non-executable)"],
      ["Excluded Legacy Coinbase Rows", hSum ? hSum.excluded_legacy_coinbase_rows : 0],
      ["Live Settled Windows Captured", m.storage.markets_live_settled],
      ["Parquet / DuckDB", p ? `pyarrow=${p.pyarrow_available}, duckdb=${p.duckdb_available}, finalized=${p.finalized_market_partitions || 0}` : "--"],
    ]);

    const trades = m.recent_trades || [];
    document.getElementById("trades-wrap").innerHTML = trades.length ? `
      <table>
        <thead><tr><th>Time (PT)</th><th>Ticker</th><th>Taker</th><th class="num">YES</th><th class="num">Qty</th></tr></thead>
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
        <thead><tr><th>Ticker</th><th>Close (PT)</th><th class="num">Strike</th><th class="num">Exp</th><th>Result</th></tr></thead>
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
      el.innerHTML = `<div class="muted">Waiting for completed live L2 market windows (${escapeHtml(r.settled_l2_markets_available || 0)} available; candles excluded).</div>`;
      return;
    }
    el.innerHTML = `
      <div class="muted note-sub">Settled L2 markets: ${escapeHtml(r.settled_l2_markets_available)} | Do-nothing control: $0.0000</div>
      <table>
        <thead>
          <tr>
            <th>Protocol</th><th class="num">Trades</th><th class="num">+3% Hits</th>
            <th class="num">Stops</th><th class="num">Timeouts</th>
            <th class="num">Net P&amp;L</th><th class="num">Fees</th>
          </tr>
        </thead>
        <tbody>
          ${protos.map((p) => `
            <tr>
              <td>${escapeHtml(p.protocol)}</td>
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
    return "-- (0t)";
  }
  const hr = splitObj.target_hit_rate !== null ? (splitObj.target_hit_rate * 100).toFixed(1) + "%" : "--";
  const pnl = Number(splitObj.total_net_pnl_usd);
  const sign = pnl > 0 ? "+" : "";
  return `${sign}$${pnl.toFixed(2)} (${hr}, ${splitObj.completed_trades}t)`;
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
      wfEl.innerHTML = `<div class="muted">Waiting for settled L2 markets...</div>`;
      zdEl.innerHTML = `<div class="muted">Waiting for settled L2 markets...</div>`;
      return;
    }
    const g = wf.shadow_activation_gate || {};
    const sp = wf.splits || {};
    const pEntries = Object.entries(wf.policies || {});

    wfEl.innerHTML = `
      <div class="muted note-sub">
        Windows: Train=${escapeHtml(sp.train ? sp.train.count : 0)} | Val=${escapeHtml(sp.val ? sp.val.count : 0)} |
        Holdout=${escapeHtml(sp.holdout ? sp.holdout.count : 0)} |
        Gate: <span class="${g.passed ? "ok" : "warn-text"}">${escapeHtml(g.passed ? "PASSED (ACTIVE SHADOW)" : g.reason)}</span>
      </div>
      <table>
        <thead>
          <tr>
            <th>Policy (250ms L2)</th>
            <th class="num">Train (60%)</th>
            <th class="num">Holdout (20%)</th>
            <th class="num">OOS (Val+Hold)</th>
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
                <td>${escapeHtml(p.label)}</td>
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
      <div class="muted note-sub">Empirical L2 +3% net target hit rate vs quadratic taker fee burden across price &amp; volatility regimes</div>
      <table>
        <thead>
          <tr>
            <th>Regime / Price Band</th>
            <th class="num">Trades</th>
            <th class="num">+3% Hits</th>
            <th class="num">Stops</th>
            <th class="num">Fees Paid</th>
            <th class="num">Net P&amp;L</th>
          </tr>
        </thead>
        <tbody>
          ${zones.map((z) => {
            const s = z.summary_250ms || {};
            const hr = s.target_hit_rate !== null && s.target_hit_rate !== undefined ? (s.target_hit_rate * 100).toFixed(1) + "%" : "--";
            return `
              <tr>
                <td>${escapeHtml(z.label)}</td>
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
