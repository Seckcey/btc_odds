# Fair-Value & `[T-60s, T)` Settlement-Lock Protocol (`exp_004`)

## 1. Governance & Relationship to Phase A–C `+3%` Baseline

Per [SINGLE_MARKET_3PCT_PROTOCOL.md](SINGLE_MARKET_3PCT_PROTOCOL.md) (Section 7, lines 134–155), the fixed `+3%` mechanical early-exit experiments (`exp_001_fixed_single_entry_3pct_baseline`, `exp_002_subpenny_calm_theta_all_window`, and `exp_003_subpenny_calm_theta_late_selective`) remain **frozen historical control arms**. None of their historical ledger rows or target definitions are altered.

This document registers a separate, versioned Phase D shadow-paper experiment:
- **Experiment ID:** `exp_004_brti_fair_value_settlement_hold`
- **Instrument & Feed Scope:** Kalshi `KXBTC15M` 15-minute Bitcoin binary contracts and Kalshi's authenticated `cfbenchmarks_value:BRTI` + `orderbook_delta` + `trade` WebSocket streams ONLY. Zero external exchange feeds.
- **Execution Mode:** Strictly `paper_readonly` (`LabConfig.execution_mode == "paper_readonly"`). Automatic live-money promotion is prohibited (`auto_promote_live = False`).

---

## 2. Economic & Mathematical Specification

### 2.1 Empirically Reconciled Settlement Boundary, Comparators, & Dual-Clock Causality
1. **Official Expiration Average (`[T - 60,000 ms, T)`):**
   - Reconciled directly against 40 consecutive official finalized `KXBTC15M` market settlements (`markets.expiration_value_text`) and live captured `cfbenchmarks_value:BRTI` frames:
     - Half-open `[T - 60,000 ms, T)` (`T - 60s .. T - 1s`, matching `avg_60s_value` emitted on the `T` frame to `3.3e-9`): **`$0.00` maximum error and `$0.00` median error across 40/40 official settlements**.
     - Right-closed `(T - 60,000 ms, T]` (`T - 59s .. T`, matching `last_60s_windowed_average_15min` at `T`): `$2.02` maximum error and `$0.38` median error vs `KXBTC15M` official `expiration_value_text`.
   - Accordingly, `exp_004` freezes **`[T - 60,000 ms, T)`** (`close_ms - 60000 <= source_ts_ms < close_ms`) for the 60 settlement slots, and **`[source_ts_ms - 60,000 ms, source_ts_ms)`** for trailing `avg_60s_value` self-consistency checks.
2. **Exact Decimal Rounding & Strike Comparators:**
   - Only the 4 explicit comparators `{"greater_or_equal", "greater", "less_or_equal", "less"}` are eligible (`floor_strike` required for `greater*`; `cap_strike` required for `less*`; missing or unknown comparator fails closed).
   - With contract rounding quantum $q = 10^{-d}$ (`d = round_digits`, default `2`, $q = 0.01$, half-quantum $h = q/2 = 0.005$) and quantized strike $K_q$:
     - When all 60 slots are causally locked (`k = 60, m = 0, missing_locked_slots = 0`), the settled value is quantized via exact `Decimal` half-up rounding to $q$ and compared directly against $K_q$, returning deterministic bounds `{1.0, 1.0}` or `{0.0, 0.0}` (`settlement_std_usd = 0.0`, `required_flip_move_usd = null`, `flip_impossible = true`).
     - While $m = 60 - k > 0$ slots remain, continuous clearance uses the exact quantized rounding boundary: $K_{\text{eff}} = K_q - h$ for `greater_or_equal`, $K_q + h$ for `greater`, $K_q + h$ for `less_or_equal`, and $K_q - h$ for `less`.
3. **Dual Clocks & Plausibility Validation:**
   - **`source_ts_ms`** (positive integer from `msg.data.time`, verified within $\pm 30\text{s}$ of `received_at_utc` with finite positive values, and re-verified from embedded `raw_json` on startup hydration) assigns each `BRTI` observation to its 1-second slot.
   - **`received_at_utc`** enforces strict causal visibility (`received_at_utc <= decision_utc`).

### 2.2 Variance-Ratio Multi-Horizon Volatility Floor & Symmetric `p_lo` / `p_hi`
At decision time $t$ with $\tau = T - t > 0$:
1. Let $k \in \{0, \dots, 60\}$ be verified locked slots in `[T - 60,000 ms, T)`, $L = \sum_{j=1}^k B_j$, $m = 60 - k$, and $S$ the latest causally received `BRTI` value (`source_age <= 1.5s`, `receipt_age <= 1.5s`). For $m > 0$:
   - Projected 60-tick settlement mean: $\widehat A = \frac{L + m S}{60}$.
   - Signed YES clearance: $g_{\text{YES}} = \widehat A - K_{\text{eff}}$ for `greater*`, and $g_{\text{YES}} = K_{\text{eff}} - \widehat A$ for `less*`.
   - Required remaining mean to cross $K_{\text{eff}}$: $S_* = \frac{60 K_{\text{eff}} - L}{m}$ (for $k > 0$), $\Delta_{\text{flip}} = |S_* - S|$.
2. **Volatility Estimator:**
   $$\hat\sigma_1 = \sqrt{VR} \cdot \max\left(\sigma_{60\text{s}},\; \sigma_{300\text{s}},\; \sigma_{1800\text{s}},\; S \cdot b_{\text{floor}}\right)$$
   with $VR = 1.25$ and 60% annualized floor $b_{\text{floor}} = 0.60 / \sqrt{365.25 \times 86400} \approx 1.067 \times 10^{-4}\text{ s}^{-1/2}$.
3. **Horizon Variance of Final Settlement Mean ($m > 0$):**
   - For $\tau \le 60\text{s}$:
     $$\operatorname{Var}(\bar S \mid \mathcal F_t) = \hat\sigma_1^2 \frac{m(m+1)(2m+1)}{6 \times 3600} + \hat\sigma_1^2 \cdot \text{missing\_locked\_slots}$$
   - For $\tau > 60\text{s}$ with $h_{\text{steps}} = \max(61, \lceil \tau \rceil)$:
     $$\operatorname{Var}(\bar S \mid \mathcal F_t) = \hat\sigma_1^2 \left[(h_{\text{steps}} - 60) + \frac{60 \times 61 \times 121}{6 \times 3600}\right]$$
4. **Tail-Robust Symmetric Probability Bounds ($z = g_{\text{side}} / \max(0.05, \sqrt{\operatorname{Var}(\bar S)})$ for $m > 0$):**
   - Unit-variance Student-$t_3$ CDF: $F_{t_3,\text{unit}}(z) = \frac{1}{2} + \frac{1}{\pi}\left[\frac{z}{1+z^2} + \arctan(z)\right]$.
   - Conservative lower bound (for entry, all $z \in \mathbb{R}$, retained in full IEEE-754 precision):
     $$p_{\text{lo}}(z) = \begin{cases} \min\left(\Phi(z / 1.5),\; F_{t_3,\text{unit}}(z)\right), & z \ge 0 \\ \min\left(\Phi(1.5 z),\; F_{t_3,\text{unit}}(z)\right), & z < 0 \end{cases}$$
   - Optimistic upper bound (for early exit, exact complement duality for all $z \in \mathbb{R}$):
     $$p_{\text{hi}}(z) = 1 - p_{\text{lo}}(-z)$$

### 2.3 Entry & Exit Rules (`exp_004`)
- **Entry (`100` contracts, `IOC` limit + fee-inclusive net-debit cap, 1 attempt per window, WS-only):**
  1. $15 \le k \le 57$ verified locked ticks (`missing_locked_slots == 0`) and $\tau \ge \max(2.5\text{s},\; \text{execution\_latency} + 2.0\text{s})$, $\tau \le 46.0\text{s}$, `seconds_elapsed >= 840s`.
  2. Authenticated WebSocket L2 book (`source_mode == "ws_stream"`, never coarse REST fallback), confirmed series `fee_multiplier`, best ask in `[$0.5500, $0.9850]`, `worst_fill_price <= $0.9850`, `spread <= $0.0060`, full 100-contract ask depth available, sufficient available paper cash, and fee-inclusive per-contract debit $c = C_{\text{entry}} / Q$ satisfies $p_{\text{lo}} - c \ge 0.0040$. Execution enforces both `limit_price = worst_fill_price` and `max_net_cost_per_contract = p_lo - 0.0040`.
  3. $|\widehat A - K_{\text{eff}}| \ge \$5.00$ and $\Delta_{\text{flip}} = |S_* - S| \ge \$50.00$.
  4. Data health & shock shields: usable non-crossed WS L2 effective book age $\max(\text{receipt\_age}, \text{exchange\_age}) \le 1.5\text{s}$ (enforced on both evaluation and fast fill paths), `BRTI` source & receipt age $\le 1.5\text{s}$, 5-second `BRTI` shock reference available with no 1s ($> 4\hat\sigma_1$) or 5s ($> 4\sqrt{\Delta t}\hat\sigma_1$) jump shock, verified complete 60-slot `[source - 60s, source)` trailing mean within `\$2.50` of Kalshi `avg_60s_value` (`avg60_verified == true`), and not inside a weekday US macro blackout (`08:25–08:35 ET`, `09:55–10:05 ET`, `13:55–14:40 ET`).
  5. `BRTI`-only ticks update valuation and order expiry without manufacturing synthetic L2 book arrivals or fills.
- **Exit (`Fair-Value Hold-by-Default`):**
  - Default: hold to official terminal (`finalized` / `settled`, never provisional `determined`) `$1.00 / $0.00` settlement (`$0.00` exit fee, **no mechanical L2 or $z$ stop-loss**).
  - Early `IOC` exit *only* when fresh WS L2 (`effective_book_age <= 1.5s`), valid `BRTI` (`missing_locked_slots == 0`), and net executable bid proceeds satisfy strict inequality $B_{\text{net}} / Q > p_{\text{hi}} + 0.0020$, submitted with both `limit_price = exit_worst_fill_bid` and strict `min_net_proceeds_per_contract = p_hi + 0.0020`.

---

## 3. Forward Paper Harm-Stop & Anytime-Valid Qualification Gate

1. **Harm-Side Circuit Breaker (Durable SQLite Experiment Latch):**
   - Permanently latches `exp_004` into `SAFETY HOLD` in SQLite (`experiment_safety_latches`) if $\ge 3$ strictly losing episodes (`net_pnl_usd < 0`) occur among the first 100 completed post-freeze paper episodes ordered by `completion_ordinal`. Survives restarts and cohort changes.
2. **Statistical Qualification Gate (Manual Review Only — Never Auto-Promotes Live Trading):**
   Evaluated strictly on forward post-freeze completed episodes (`opened_at_utc >= forward_start_utc`) matching the exact frozen `cohort_spec_hash` (never admitting legacy unhashed or policy-only episodes):
   - **Continuous-Shortfall Time-Uniform Supermartingale Surplus:** With scale $M_{\text{face}} = \max(100, \max_i Q_i)$ and exact realized net proceeds $R_i = C_i + \text{PnL}_i \in [0, Q_i]$, define bounded shortfall $X_i = \operatorname{clamp}((Q_i - R_i)/M_{\text{face}}, 0, 1) \in [0, 1]$ (handling both settlement holds and early exits without over-crediting). Require $\sum_i (Q_i - C_i - 0.002 Q_i) - M_{\text{face}} U > 0$, where $U = \min_{\lambda \in \{0.25, 1, 4\}} \frac{\ln(3M / 0.05) + \lambda \sum_i X_i}{1 - e^{-\lambda}}$.
   - **Null-Exact Excess-Margin Log-Space Betting E-Process:** Using predictable entry exposure $D_i = C_i + 0.002 Q_i > 0$ so worst-case loss ($R_i = 0, \text{PnL}_i = -C_i$) yields $r_i = \frac{\text{PnL}_i - 0.002 Q_i}{C_i + 0.002 Q_i} = -1$ identically without clipping and $\mathbb{E}[1 + 0.5 r_i \mid \mathcal{F}_{i-1}] \le 1$ under the null $\mathbb{E}[\text{PnL}_i \mid \mathcal{F}_{i-1}] \le 0.002 Q_i$:
     $$\ln K_n = \sum_{i=1}^n \ln\left(1 + 0.5 \cdot \frac{\text{PnL}_i - 0.002 Q_i}{C_i + 0.002 Q_i}\right) \ge \ln(20.0)$$
   - **Anytime-Valid Ville Mixture Loss-Rate Upper Bound:** Time-uniform 95% upper confidence sequence $q_{U,\text{anytime}}(k_{\text{loss}}, n; 0.05/M) < 0.8 q^*$ from the 3-point Ville Bernoulli supermartingale mixture $c \in \{0.05, 0.25, 0.50\}$.
   - **One-More-Loss Catastrophe Test:** $\sum_i \text{PnL}_i - \max(\max_i C_i, \max |\text{realized loss}|) > 0$.
   - **Calendar Breadth:** Fills across $\ge 30$ distinct UTC days with max single-day episode share $\le 20\%$.
