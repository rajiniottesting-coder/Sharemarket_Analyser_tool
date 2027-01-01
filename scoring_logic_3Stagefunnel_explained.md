# Scoring · Verdict · Funnel — Complete Logic Explained

This is the single source of truth for how the pipeline turns ~5,150 daily bhav rows into **100 final stocks**, each with a **Composite Score (0–100)** and a **Verdict (BUY / OVERVALUED / WATCHLIST / NEUTRAL / AVOID)**.

Read it top-to-bottom and you'll understand the entire decision chain.

> **Current-state note (December 2026, v17.25).** Parts 1–3 below — the funnel, the five sub-scores, the composite and the verdict — still describe the code accurately: the scoring and screening modules have not changed since v16.4 (Beneish anti-trigger now fires at M > −1.78). What has changed *around* them since this document was last revised:
>
> - **LLM.** Google Gemini was removed in v17.10. One company OpenAI-compatible endpoint now does two jobs: headline sentiment for the analysed stocks (Section 5A.6, feeds the sentiment sub-score: POSITIVE +4 / NEGATIVE −5) and Block H notes for **Gold picks and open positions only** (generated after the tracker runs, cached per day). The AVOID-skip in Step 6 below is therefore historical.
> - **Gold filter.** A market-regime gate (no Gold when the Nifty is > 2 % below its 20-day SMA) followed by **16** conditions — the 11 described here plus ROE ≥ 10 %, PEG ≤ 8, 3-day momentum ≥ 0, a sector-cycle check and "not plain DEEP VALUE" (v17.24); the margin of safety must be 15–40 % (v17.25, was up to 100 %).
> - **Trade plan.** Stop-loss = ATR-14 × horizon multiplier, adjusted for sector tier and volatility regime, bounded 4.5–15 % (SHORT TERM ≤ 7 %). A single Target = 1.3× / 1.5× / 1.8× the SL distance by regime; T2/T3 are dormant.
> - **Outcome tracking.** Every Gold pick is logged and walked forward daily (live trailing stop, shadow stop, continuation audit) into the 🎯 Performance sheet, which shows picks since 29-Dec-2026.
> - **Splits and bonuses.** Stored prices are restated on the ex-date from NSE's own file (v17.25), so momentum, RSI and averages no longer read a bonus as a crash.
>
> For the full current pipeline see `pipeline_reference.html`; for every change since v12.6.1 see the version history in `readme.md` / `CLAUDE.md`.

---

## Table of contents

- **Part 1 — The Three-Stage Funnel** (how 5,150 stocks become 100)
  - 1.1 Stage 1: Structural eligibility filter
  - 1.2 Stage 2: Quality score /35
  - 1.3 Stage 3: Priority ranker + overrides + cap mix
  - 1.4 Worked example of a stock moving through the funnel
- **Part 2 — The Scoring Engine** (how those 300 stocks get composite scores)
  - 2.1 Big picture — one stock's journey
  - 2.2 Stage A — Base weighted score
  - 2.3 Stage B — Adjustments & bonuses
  - 2.4 Stage C — Forensic quality adjustment (v10.9)
  - 2.5 Stage D — Verdict derivation
- **Part 3 — Worked Scoring Examples**
- **Part 4 — Other v10.9 Analysis Improvements**
- **Part 5 — What Hasn't Changed**
- **Part 6 — Where to Look in the Code**
- **Part 7 — Where This Is Documented for End Users**

---

# PART 1 — The Three-Stage Funnel

Every morning, the pipeline has to decide which 300 stocks (100 until v17.26.2) (out of ~5,200 traded on NSE+BSE) deserve the full treatment — yfinance fundamentals, forensics, technicals, news sentiment, scoring (and, for Gold picks and open positions, LLM investor notes). That decision is made in **three cascading stages**, from cheapest filter to most selective.

```
~5,200 stocks (≈ 7,600 raw NSE + BSE bhav rows; a dual-listed stock counted once)
      ↓  Stage 1: structural hygiene filter
~1,900 tradeable candidates          (run logs 28-Aug to 22-Oct 2026: 1,838–1,997)
      ↓  Stage 2: tradeable-quality score /35
~1,600 quality-passing stocks        (same logs: 1,509–1,696)
      ↓  Stage 3: priority ranker + 5 overrides + cap mix
   100 final candidates
      ↓
   Scoring + verdict + AI (Part 2)
```

The key design principle: **cheap filters first**. Stage 1 runs microseconds per stock (regex + comparisons). Stage 2 reads only bhav-copy columns (milliseconds). Stage 3 runs one batch SQL + priority scoring. Only these ~100 final stocks touch the expensive downstream layers (yfinance, forensic engine, the LLM). That's what keeps this running free-tier on GitHub Actions.

## 1.1 Stage 1 — Structural Eligibility Filter

**File:** `screening/pre_screener.py::stage_1_filter`
**Goal:** remove stocks that shouldn't be analysed at all — not because they're bad investments, but because they're **structurally ineligible** (not real equities, illiquid, or in an artificial price state).

### The filters (in execution order)

| # | Filter | Rule | What it catches |
|---|---|---|---|
| V0a | Fund series | `sc_group ∈ {"EF","MF","IF","IR","BE"}` | BSE-tagged ETFs, mutual funds, InvITs, REITs, bond ETFs |
| V0b | Symbol patterns | ~67 keywords: `LIQUIDBEES`, `GOLDBEES`, `NIFTYBEES`, `SETFNIF50`, `NETFMID`, any `*ETF`, `*BEES`, `*LIQUID`, `*ADD`, `*INDEX` | NSE-listed funds without BSE sc_group |
| V0c | Liquid-fund NAV | Close ₹995–₹1,005 AND symbol contains LIQUID/LIQ/CASH | Liquid funds trading at ₹1,000 NAV |
| V1 | No trading | `volume == 0` | Listed but quiet — no signal |
| V7 | Circuit-hit | `abs((close − prev_close) / prev_close) ≥ 19.9%` | Stock hit ±20% circuit — price is artificial |
| V4 | Penny stock | `close < ₹10` | ₹0.05 tick dominates movements; shell-company risk |
| V8 | Suspended | `suspended=True` OR `status == "SUSPENDED"` | Explicitly halted by exchange |
| V3 | Low delivery | `delivery_pct < 40%` (bypass-able via `watchlist_override`) | Intraday speculation, no real investor participation |
| V9 | Illiquid SME | `"SME" in exchange_tag` AND `turnover < ₹5L` | SME stocks where price = 1-2 trades of noise |

### What Stage 1 is NOT

**Stage 1 is hygiene, not judgment.** A fundamentally excellent stock that happens to be illiquid today will fail Stage 1 exactly like a fraud would. That's intentional — the downstream layers need volume, delivery, and price-movement signals to work. No point spending yfinance quota on a stock where the signals are noise.

### Typical result

```
✅ Stage 1 Complete: 5150 → 1834 candidates
(dropped: no_vol=0, penny=590, low_deliv=2470, circuit=9, sme_illiquid=0, suspended=0)
```

Most drops are `low_delivery` (majority of stocks are intraday-speculation-dominated) and `penny`.

## 1.2 Stage 2 — Quality Score /35

**File:** `screening/pre_screener.py::stage_2_fundamental_scorer`
**Goal:** score the Stage-1 survivors on **tradeability quality** — NOT business fundamentals. That's Part 2's job. Stage 2 asks: "is this stock liquid enough and institutionally-interesting enough that downstream expensive analysis is worth spending on it?"

### Three hard drops before scoring starts

| # | Rule | Why |
|---|---|---|
| HD1 | `0 < turnover < ₹2 Lakh` | Too illiquid to buy meaningfully — even ₹50k could move the price |
| HD2 | `0 < delivery_pct < 30%` | Pure speculation; clears Stage 1's 40% but below the *quality* bar |
| HD3 | `0 < close < ₹20` | Raises the penny floor from Stage 1's ₹10 |

### The 7-criterion score (5 points each, max = 35)

| # | Criterion | Threshold | Interpretation |
|---|---|---|---|
| B1 | Delivery ≥ 50% | +5 | Basic institutional interest |
| B2 | Delivery ≥ 65% | +5 | Strong institutional conviction |
| B3 | Turnover ≥ ₹10 L | +5 | Minimum meaningful liquidity |
| B4 | Turnover ≥ ₹50 L | +5 | Good trading liquidity |
| B5 | Price ≥ ₹50 | +5 | Avoids micro-speculative zone |
| B6 | Price ≥ ₹200 | +5 | Mid-to-large quality zone |
| B7 | Exchange = DUAL_LISTED | +5 | NSE+BSE = broader access |

**Threshold to pass Stage 2: score ≥ 15** (must satisfy at least 3 of 7).

### The cap_category estimate

At the end of Stage 2, each row gets a cap category based on today's turnover (proxy for market cap since real cap hasn't been fetched from yfinance yet):

- Turnover ≥ ₹50 Cr → `LARGE CAP`
- Turnover ≥ ₹10 Cr → `MID CAP`
- Turnover ≥ ₹1 Cr → `SMALL CAP`
- Otherwise → `MICRO CAP`

### Typical result

`Stage 2 Complete: 1594 stocks qualified (from 1834 input)` — about 87% survive.

## 1.3 Stage 3 — Priority Ranker + Overrides + Cap Mix

**File:** `screening/priority_ranker.py::get_top_candidates`
**Goal:** pick **300 stocks** (`ANALYSE_N`, v17.27; 100 before) from the ~1,600 Stage-2 survivors, balancing three objectives:

1. Prefer stocks with the best **liquidity + quality signal today**
2. Force-include stocks hitting **specific catalyst triggers** (override rules)
3. Keep a balanced **cap mix** across LARGE/MID/SMALL/MICRO

### Step 1 — Batch pre-fetch (v10.13 — NEW)

At function entry, two SQL queries run ONCE for the whole df (instead of ~3,000 per-row queries):

- `_avg_vol_cache = get_20d_avg_vol_batch(all_symbols)` — 20-day volume average for every Stage-2 survivor via a single windowed SQL. **107× faster** than pre-v10.13 per-symbol calls.
- `_prior_map = get_prior_analysis_map()` — yesterday's scores and verdicts from `latest_analysis_results`. Returns `{symbol: {last_score, last_verdict, date, days_since}}`. **Empty dict on first-ever run** — first-run-safe.

If `_prior_map` is non-empty, three new columns are attached to the df:
- `last_claude_score` — last run's composite score
- `last_claude_verdict` — last run's verdict string
- `days_since_analysis` — `(today − last_analysis_date).days`

### Step 2 — The priority score formula

Every Stage-2 survivor gets a `priority_score` (0–100) computed with the **normalize-then-weight** pattern:

```
priority_score = (vol_spike / 5)    × 25     # cap spike at 5× to prevent ETF-arb dominance
               + (stage2_score / 35) × 30     # Stage 2 quality flows directly in
               + (delivery_pct / 100) × 20    # institutional participation fine-grained
               + (cap_bonus)         × 15     # LARGE=1.0, MID=0.67, SMALL=0.33, MICRO=0
               + (turnover_bonus)    × 10     # ≥₹5Cr=1.0, ≥₹1Cr=0.6, ≥₹10L=0.3
```

Weights sum to **100** — so priority_score is "percent of maximum possible signal today."

**Why those specific weights?** The v1 formula had `vol_spike = 40` which caused ETF arbitrage to dominate. v2 dropped it to 25 and added `cap_bonus` so LARGE caps don't get crushed by MICROs on vol-spike days.

**Why cap the volume spike at 5×?** ETFs and arbitrage instruments can legitimately trade 20–50× their "average" on a given day — they're plumbing, not signal. Stage 1 filters most out, but the cap prevents the few that slip through from dominating.

**Why bucket turnover (not continuous)?** Liquidity is not linear. ₹10L → ₹1Cr changes everything (actually tradeable). ₹5Cr → ₹50Cr doesn't change much for retail scale. Buckets reflect real tradeability thresholds.

### Step 3 — Five override rules (v10.13 activated O4 & O5)

Overrides force a stock into the list REGARDLESS of priority_score. Rules fire in priority order `O1 > O2 > O3 > O4 > O5`, deduplicated, capped at **20 % of the list** (60 of 300). The remaining slots fill by pure priority ranking.

| Rule | Condition | Status | Purpose |
|---|---|---|---|
| **O1** Watchlist | `watchlist_override = True` | Active | Personal follow-list |
| **O2** Announcement | `announcement_today = True` | Active but free-tier has no source | Corporate action day |
| **O3** Spike pre-trigger | `vol_ratio ≥ 3× AND delivery ≥ 60%` | Active | Unusual-activity catch |
| **O4** Score deterioration | `last_claude_score ≥ 60 AND today's stage2_score < 15` | **v10.13 activated** | Previously-good stock whose trading quality just collapsed |
| **O5** Expiry re-check | `7 ≤ days_since_analysis < 99` | **v10.13 activated** | Re-check stocks dropped off ranking every 7 days |

**Why `days_since_analysis < 99`?** On first-ever run, the table is empty and `days_since` defaults to 99 for everyone. Without the `<99` guard, every stock would flood the overrides. The guard makes O5 no-op on first run (behaves identical to pre-v10.13).

**Pre-v10.13**, O4 always returned False (column was never populated) and O5 was explicitly hardcoded to False. Effective override rules were O1 + O2 + O3. v10.13 activated O4 + O5 by populating the data these rules need from `latest_analysis_results`.

### Step 4 — Cap-tier diversification

After overrides lock in, the remaining slots fill from the priority-ranked pool with constraints:

```python
SHARE_LARGE       = 0.20  # at least 20 % LARGE CAP (60 of 300)
SHARE_MID         = 0.15  # at least 15 % MID CAP (45 of 300)
SHARE_SMALL_MICRO = 0.65  # at most 65 % SMALL + MICRO combined (195 of 300)
```

The filler loop walks priority-ranked non-override stocks, skipping SMALL/MICRO picks once the counter hits 195. This prevents a theme-day where 80 small-caps are all spiking from flooding the list.

### Step 5 — Selection reason + verdict-priority sort

- Each stock gets a `selection_reason` string (e.g., "Large-cap institutional quality; strong institutional delivery 72%; significant volume surge 3.2× avg") — feeds directly into the AI prompt.
- Final df is sorted by `verdict` (BUY → OVERVALUED → WATCHLIST → NEUTRAL → AVOID), then `priority_score` within tier. This determines Excel row order.

### Step 6 — AVOID-skip for AI (v10.13 FIX #1 — historical)

> Superseded in practice by v17.10: AI notes are now generated only for Gold picks and open positions, so AVOID stocks are out of scope anyway. The guard below is still in the code.

Stage 3 returns 300 stocks, the ones a list of 100 would have held first (`in_core`). Section 6 then computes composite scores and verdicts. In the v10.13 design, Section 7/8 then called Gemini for every non-AVOID stock. Here's where v10.13 saved quota:

```python
for _idx, _stock in enumerate(final_100_list):
    _v = str(_stock.get("verdict", "") or "").upper()
    if _v.startswith("AVOID"):
        _avoid_indices.add(_idx)       # will get placeholder
    else:
        _ai_input_stocks.append(_stock)  # sent to Gemini
```

AVOID-verdict stocks (composite < 38) get a fixed placeholder instead of burning a Gemini call. Observed waste pre-v10.13: 8 AVOID stocks in a 88-stock run (9% of quota).

## 1.4 Worked Funnel Example — "TATAMOTORS" on a normal day

Imagine TATAMOTORS trades as follows today:

```
Price close    : ₹850
Prev close     : ₹840  (+1.19% — well below circuit)
Volume         : 3,200,000 shares (today)
20d avg volume : 2,500,000 shares
Turnover       : ₹272 Cr
Delivery %     : 64%
Exchange tag   : DUAL_LISTED
Sector         : Auto
```

### Stage 1 checks

- Not an ETF (clean Auto stock) ✓
- Volume > 0 ✓
- Day change 1.19% < 19.9% ✓
- Price ₹850 > ₹10 ✓
- Not suspended ✓
- Delivery 64% > 40% ✓
- Not SME ✓
- **Passes Stage 1** → moves to Stage 2

### Stage 2 checks

Hard drops: turnover ₹272 Cr > ₹2L ✓ · delivery 64% > 30% ✓ · price ₹850 > ₹20 ✓

Scoring:
- B1 (deliv ≥ 50%) → +5 ✓
- B2 (deliv ≥ 65%) → not quite (64%) → 0
- B3 (turnover ≥ ₹10L) → +5 ✓
- B4 (turnover ≥ ₹50L) → +5 ✓
- B5 (price ≥ ₹50) → +5 ✓
- B6 (price ≥ ₹200) → +5 ✓
- B7 (DUAL_LISTED) → +5 ✓

**stage2_score = 30**. Passes threshold (≥15). Turnover ≥ ₹50 Cr → `cap_category = LARGE CAP`.

### Stage 3 checks

**Priority score:**

| Component | Calculation | Points |
|---|---|---|
| Vol spike | `min(3.2M / 2.5M, 5) / 5 × 25 = 1.28 / 5 × 25` | 6.4 |
| Stage 2 quality | `30 / 35 × 30` | 25.7 |
| Delivery | `64 / 100 × 20` | 12.8 |
| Cap bonus | LARGE = 1.0 × 15 | 15.0 |
| Turnover bonus | ₹272 Cr ≥ ₹5 Cr → 1.0 × 10 | 10.0 |
| **TOTAL** | | **69.9** |

**Overrides:** no watchlist flag, no announcement, vol spike 1.28× is below O3's 3× threshold. Assume TATAMOTORS was analysed yesterday (days_since_analysis = 1) with last_score = 72 → O4 needs today's stage2 < 15 (stage2 is 30, doesn't fire), O5 needs days_since ≥ 7 (doesn't fire). **No override.**

**Ranking placement:** priority_score 69.9 is solid — comfortably in the top 80 ranked picks. TATAMOTORS makes the list via pure priority ranking.

### Then what?

Sections 3–6 run: yfinance pulls fundamentals, forensics engine computes Altman Z / Earn Quality / ND-EBITDA / Int Coverage, technicals compute RSI / MACD / Supertrend, scoring engine computes the composite score (Part 2 below), verdict is derived. (Section 5A.6 has already added headline sentiment.) If the stock then passes the Gold filter, or is an open position, the company LLM writes its Block H note after the outcome tracker runs. The Excel gets generated.

---

# PART 2 — The Scoring Engine

Now that we have the stocks, each one goes through `ScoringEngine.calculate_composite_score()` which runs **four stages in this exact order**:

```
Stage A: Base Weighted Score    (sub-scores × weights)        →  0-100 baseline
Stage B: Adjustments & Bonuses   (MoS, Spike, Early, Risk)    →  modifies baseline
Stage C: Forensic Quality Adj    (v10.9 — Altman Z, etc.)     →  ±8/−10 cap
Stage D: Verdict Derivation      (cap-aware thresholds + MoS) →  BUY / OVERVALUED / etc.
```

Final output: `{composite_score, verdict, confidence, label, forensic_adj, forensic_factors}`.

## 2.1 Big Picture — One Stock's Journey

Every stock enters scoring with 5 sub-scores already computed upstream (in `master_funnel.py` Section 6):

| Sub-score | 0-100 range | What it captures | Example inputs |
|---|---|---|---|
| **Fundamental** | `f_raw` | Business quality | PE, ROE, D/E, Margins, Growth, FCF Yield |
| **Technical** | `t_raw` | Price trend health | RSI, MACD, Supertrend, ADX, MFI, Stoch |
| **Early Entry** | `e_raw` | Momentum before consensus | 12 signals: vol spike, MACD+ST confluence, 52W breakout, FII accum |
| **Sentiment** | `sent_raw` | Informed market mood | FII 3Q trend, insider buy, news sentiment, pledge direction |
| **Safety** | `safe_raw` | Defensive quality | Beta (regression vs Nifty 50 since v17.23), D/E, FCF positive, BS Health flag |

## 2.2 Stage A — Base Weighted Score

```
base_score = f_raw × 0.389
           + t_raw × 0.333
           + e_raw × 0.167
           + safe_raw × 0.111
           + (sent_raw − 50) × 0.10      ← only when sentiment is "informed"
```

The four parts keep the proportions 35 : 30 : 15 : 10 among each other. Sentiment moves the result by at most 5 points either way, around its neutral value of 50: **good signals only add, bad ones only take away**.

**Informed** means that at least one of these fired (otherwise the part is left out):
- FII 3Q trend is `UP` or `DOWN`
- Insider Buy Alert is `YES`
- Promoter QoQ Δ or DII QoQ Δ is not zero
- News Sentiment is `POSITIVE` or `NEGATIVE`
- Pledge Direction is `FALLING` or `RISING`

**Until v17.27** an informed stock was scored as 0.35 / 0.30 / 0.15 / 0.10 + sentiment × 0.10, which is 0.9 × the four parts + 0.1 × sentiment. As sentiment sits near 50, any signal pulled a strong stock down and a weak one up, whatever the signal said: EICHERMOT fell from 75.98 to 74.10 on POSITIVE news (31-Dec-2026).

The `weights_used` field in the output is `"with sentiment"` or `"without sentiment"`.

## 2.3 Stage B — Adjustments & Bonuses

Four modifiers were designed for this stage; three are live:

> **Correction (v17.23 audit, 28-Dec-2026):** the spike bonus described below has never reached the live score, because the spike count is computed after the composite. The worked examples that add it are too high by that amount. It stays off until there is evidence for it.

| Modifier | Range | Trigger |
|---|---|---|
| **MoS Adjustment** | −10 to +12 | From `fair_value_engine.py` based on CFV-CMP gap: `>40%: +12`, `>25%: +8`, `>10%: +4`, `<−15%: −5`, `<−30%: −10` |
| **Spike Bonus (not live)** | 0 to +10 | `spike_count × 2` (6 triggers × 2 pts each). Capped at **+3** if `f_raw < 55` — momentum can't rescue weak fundamentals |
| **Early Mover Bonus** | 0 or +5 | `+5` if `early_entry_score ≥ 50` |
| **Anti-Trigger Penalty** | 0 or −10 | `−10` if `risk_flag_active` (pledge + Beneish/Altman + CFO/PAT mismatch) |

After Stage B:

```
final_score = base_score + mos_adj + spike_bonus + early_bonus − risk_penalty
```

## 2.4 Stage C — Forensic Quality Adjustment (v10.9)

**The gap this fills:** v10.2–v10.8 populated forensic fields (Altman Z, ND/EBITDA, Int Coverage, Earn Quality) but scoring never used them. Now they act as a **quality gate** — max +8 bonus, −10 floor. Fundamental/technical remain primary; forensic is the tiebreaker.

### The 4 forensic factors

| Factor | Formula | Bonus | Penalty |
|---|---|---|---|
| **Altman Z** | Composite bankruptcy predictor (5 ratios, a full year of sales); not for banks, lenders, insurers (v17.26) | **+3** if ≥ 3.0 (safe zone) | **−5** if < 1.8 (distress zone) |
| **Earn Quality** | CFO / PAT categorical bucket (v10.8) | **+2** if HIGH (CFO/PAT ≥ 0.8) | **−3** if LOW (CFO/PAT < 0.5) |
| **ND / EBITDA** | (Total Debt − Cash) / annual EBITDA | **+1** if < 1.0 (strong solvency) | **−2** if > 5.0 (high leverage) |
| **Int Coverage** | EBIT / Interest Expense | **+2** if > 5× (comfortable) | **−3** if < 1.5× (distress) |

### Key rules

- **All four factors accumulate.** A stock with Altman Z ≥ 3, Earn Quality HIGH, ND/EBITDA < 1, and Int Coverage > 5× gets `+3 + 2 + 1 + 2 = +8` (capped at +8).
- **Missing data → no adjustment.** `"—"`, `None`, `""`, `"N/A"` all return `None` from `_fnum()` and contribute 0. This protects small-caps without forensic data.
- **Grey zones don't adjust.** Altman Z between 1.8–3.0, Earn Quality MODERATE, ND/EBITDA between 1.0–5.0, Int Coverage between 1.5–5.0 all contribute 0.
- **Caps: +8 max, −10 min.** Even if every factor fires, a stock can't gain more than +8 or lose more than −10 on forensic alone.

### Output

```python
{
    "forensic_adj":     3,                                       # signed integer
    "forensic_factors": "AltmanZ≥3:+3|EQ=HIGH:+2|ND/EBITDA<1:+1",  # pipe-separated
}
```

Then:

```
final_score = final_score + forensic_adj   (then clamped to 0-100)
```

## 2.5 Stage D — Verdict Derivation

Cap-aware thresholds from `CAP_THRESHOLDS`:

| Cap tier | BUY ≥ | WATCHLIST ≥ | AVOID < |
|---|---|---|---|
| LARGE | 60 | 50 | 38 (universal) |
| MID   | 63 | 53 | 38 |
| SMALL | 66 | 56 | 38 |
| MICRO | 70 | 60 | 38 |

**Why cap-aware:** Small-caps are riskier → must score higher to overcome that risk.

### Decision tree

```
IF final_score < 38:
    verdict = AVOID

ELIF final_score ≥ BUY threshold for cap:
    # Passed the quantitative bar — now check MoS gate
    IF MoS% ≤ −10%:
        # Great business but overpriced
        verdict = OVERVALUED
        # Exception — "Tech Override": relax gate to MoS ≤ −20% IF:
        #   score ≥ 70 AND Supertrend=BUY AND Sector Stage 2
        #   (strong signals outweigh valuation premium)
    ELIF informed_dimensions < 3:        # v10.17 data-completeness guard
        # Score qualifies for BUY but too few sub-scores were informed —
        # demote to WATCHLIST with a "(thin data)" annotation
        verdict = WATCHLIST  (thin data)
    ELSE:
        verdict = BUY

ELIF final_score ≥ WATCHLIST threshold:
    verdict = WATCHLIST

ELSE:
    verdict = NEUTRAL
```

### Confidence dots (Session 24)

How far is the score from the decisive threshold?

| Zone | Distance | Confidence | Display |
|---|---|---|---|
| BUY / OVERVALUED / WATCHLIST | ≥ 5 points above threshold | HIGH | ●●● |
| BUY / OVERVALUED / WATCHLIST | 2 to 5 points above | MEDIUM | ●●○ |
| BUY / OVERVALUED / WATCHLIST | 0 to 2 points above | LOW (cliff zone) | ●○○ |
| AVOID | > 5 points below 38 | HIGH | ●●● |
| AVOID | 2 to 5 below 38 | MEDIUM | ●●○ |
| AVOID | 0 to 2 below 38 | LOW | ●○○ |
| NEUTRAL | ≥ 8 points above 38 | HIGH | ●●● |
| NEUTRAL | 4 to 8 above 38 | MEDIUM | ●●○ |
| NEUTRAL | 0 to 4 above 38 | LOW | ●○○ |

The final Excel **Verdict** column shows both: `BUY ●●●` or `OVERVALUED ●●○`.

### Data-completeness guard (v10.17)

**Why this exists.** Three of the five sub-scores (Technical, Safety, Sentiment) start at a neutral base of 50, and Fundamental starts at 45–55. If a stock has very little real data, its sub-scores all sit near base, and a few small bonuses plus a generous MoS adjustment can push the composite past the BUY threshold without the system having actually verified anything about the business. The data-completeness guard prevents this by requiring at least 3 of 5 sub-score dimensions to be **"informed"** before a BUY is allowed.

**What "informed" means** (per `_count_informed_dimensions` in `scoring_engine.py`):

| Dimension | Informed when... |
|---|---|
| Fundamental | `fundamental_score` is at least **6 points away** from its Stage-2-derived base (45 + s2/30 × 10) — i.e. at least one moderate bucket bonus or penalty fired |
| Technical | `technical_score` is at least 6 points away from neutral 50 |
| Safety | `safety_score` is at least 6 points away from neutral 50 |
| Sentiment | At least one of 6 paid/AI signals fired (FII trend / insider / Promoter QoQ / DII QoQ / news sentiment / pledge direction) |
| Early Entry | `early_entry_score > 0` (EE has zero base, so any positive score means a signal fired) |

**The threshold:** `MIN_INFORMED_FOR_BUY = 3` (configurable class constant).

**What gets demoted:** Only **BUY** verdicts on stocks with `informed_count < 3`. They become `WATCHLIST ●●● (thin data)` instead. The "(thin data)" annotation in the verdict-display string makes the demotion visible at a glance.

**What is NOT affected:**
- **OVERVALUED** — already advises waiting, so it doesn't need the gate
- **WATCHLIST / NEUTRAL / AVOID** — already conservative
- Stocks with 3+ informed dimensions — verdict unchanged

**New output fields** in the dict returned by `calculate_composite_score`:
- `data_completeness` — integer 0–5, the count of informed dimensions
- `data_gate_applied` — bool, True only when a BUY was demoted

**Defensive design.** The counting logic is wrapped in a `try/except` that returns 5 (fully informed → no demotion) on any unexpected error, so the new check can never break a working pipeline run.

---

# PART 3 — Worked Scoring Examples

### Example 1 — Blue-chip large-cap with strong forensics

```
Inputs:
  Fundamental = 72, Technical = 65, Early Entry = 35
  Sentiment = 55 (informed), Safety = 70
  MoS% = 18, Spike count = 2
  Altman Z = 4.5, Earn Quality = HIGH, ND/EBITDA = 0.5, Int Coverage = 12×
  Cap = LARGE

Stage A: 72×.389 + 65×.333 + 35×.167 + 70×.111 + (55−50)×.10
       = 28.01 + 21.65 + 5.85 + 7.77 + 0.50 = 63.77

Stage B: + MoS adj (+4 for 10-25% band) + spike (2×2=4, f≥55 so full)
         + Early (EE<50, no bonus) − Risk (no flag)
       = 63.77 + 4 + 4 + 0 − 0 = 71.77

Stage C forensic: +3 (Altman≥3) + 2 (EQ HIGH) + 1 (ND<1) + 2 (IC>5×) = +8 (capped)
       = 71.77 + 8 = 79.77

Stage D: LARGE cap, threshold 60. Score 80 ≥ 60. MoS +18 > −10 → BUY.
         Distance = 79.77 − 60 = 19.77 → HIGH confidence.

Output: "BUY ●●●" with forensic_factors="AltmanZ≥3:+3|EQ=HIGH:+2|ND/EBITDA<1:+1|IC>5x:+2"
```

### Example 2 — Expensive quality business

```
Inputs:
  Fundamental = 80, Technical = 75, Early Entry = 40, Sentiment = 60, Safety = 75
  MoS% = −25 (expensive), Spike = 3
  Altman Z = 3.2, Earn Quality = HIGH, ND/EBITDA = 0.3, Int Coverage = 15×
  Cap = MID

Stage A: 80×.389 + 75×.333 + 40×.167 + 75×.111 + (60−50)×.10 = 31.12 + 24.98 + 6.68 + 8.33 + 1.0 = 72.1

Stage B: − MoS adj (−5 for −15 to −30%) + spike (3×2=6) + 0 + 0 = 73.1

Stage C forensic: +3 + 2 + 1 + 2 = +8 (capped)
       = 81.1

Stage D: MID cap threshold 63. Score 81 ≥ 63. But MoS = −25 < −10 → OVERVALUED
         (unless Tech Override fires: score ≥ 70 ✓, but need to check Supertrend=BUY
          AND Sector Stage 2 too — let's say Sector Stage = Stage 1, override doesn't fire)

Output: "OVERVALUED ●●●" — "Quality business, wait for a pullback"
```

### Example 3 — Distressed small-cap

```
Inputs:
  Fundamental = 45, Technical = 40, Early Entry = 20, Sentiment = 50, Safety = 35
  MoS% = 30, Spike = 0
  Altman Z = 1.2 (DISTRESS), Earn Quality = LOW, ND/EBITDA = 7.5, Int Coverage = 0.8
  Cap = SMALL

Stage A (no sentiment signal): 45×.389 + 40×.333 + 20×.167 + 35×.111
       = 17.5 + 13.3 + 3.3 + 3.9 = 38.0

Stage B: + MoS (+8 for 25-40%) + spike 0 + 0 + 0 = 46.0

Stage C forensic: −5 (Altman<1.8) −3 (EQ LOW) −2 (ND>5) −3 (IC<1.5) = −13 (capped at −10)
       = 36.0

Stage D: Score 36 < 38 → AVOID.

Output: "AVOID ●○○" — forensic penalty revealed a bankruptcy risk the MoS discount
         was hiding. THIS IS WHY v10.9 FORENSIC INTEGRATION MATTERS.
```

Notice Example 3: **before v10.9**, this stock would have scored 46 → WATCHLIST. After v10.9, forensic quality adjustment correctly flags it as AVOID.

### Example 4 — The end-to-end flow for a good stock (layman version)

Imagine INFY trades today with:
- Delivery 78%, turnover ₹320 Cr, price ₹1,520, volume 2.3× 20-day avg
- Cap category: LARGE
- Yesterday's score was 74 → BUY

**Stage 1:** Large-cap stock, trading normally, not an ETF, delivery well above 40% → PASSES.

**Stage 2:** Delivery ≥ 65 (+5+5), turnover ≥ ₹50 L (+5+5), price ≥ ₹200 (+5+5), dual-listed (+5) → **Stage 2 score = 35/35**. Cap → `LARGE CAP` (turnover > ₹50 Cr).

**Stage 3:**
- Priority score: vol-spike ~11.5 + stage2-quality 30 + delivery 15.6 + cap 15 + turnover 10 = **82.1** (very high)
- O5 (expiry) doesn't fire because days_since = 1 (analysed yesterday)
- No override needed — ranks in top 10 by priority
- Makes the list via priority ranking

**Section 6 computes:**
- fundamental_score 70, technical_score 75 (RSI 61, MACD BUY, ST BUY), early_entry 45, sentiment 55 (informed via FII 3Q trend UP), safety 72
- MoS% = +12 → +4 MoS adj
- Spike count = 2 → +4 (f_raw 70 ≥ 55, full bonus)
- EE 45 < 50 → no early bonus
- No risk flag
- Altman Z 4.1 → +3, Earn Quality HIGH → +2, ND/EBITDA 0.4 → +1, Int Coverage 8× → +2 → total +8 (capped)

**Stage A base:** 70×.389 + 75×.333 + 45×.167 + 72×.111 + (55−50)×.10 = 27.23 + 24.98 + 7.52 + 7.99 + 0.5 = **68.21**
**+ Stage B:** 68.21 + 4 (MoS) + 4 (spike) = **76.21**
**+ Stage C forensic:** 76.21 + 8 = **84.21**
**Stage D:** LARGE threshold 60 → score 84 ≥ 60. MoS +12 > −10 → **BUY**. Distance 24.21 → **HIGH confidence**.

**Excel shows:** `BUY ●●●` with composite score 84.21.

**Section 7/8:** in today's pipeline INFY gets an LLM Block H note only if it also passes the Gold filter (or is an open position); the note then appears on the Gold sheet and in the Performance sheet's AI Card column.

---

# PART 4 — Other v10.9 Analysis Improvements

Beyond scoring, v10.9 also improved three other analyses:

### A. Resist 2 / Support 2 — now prior 52-week levels (v12.4 / v12.6)

**Before v10.9:** `res2 = rolling(40).max()` — for momentum stocks near highs, R1 and R2 were identical (87 % of stocks).

**v10.9 attempted fix:** `res2 = rolling(252).max()` over the full series — *but* whenever the 52-week max landed inside the most recent 20 trading days (a fresh breakout), the 252-day max equalled the 20-day max and **R1==R2 still collapsed for ~88 % of production rows**. The bug returned silently because of momentum-stock concentration in the funnel.

**v12.4 fix:** `res2` now rolls over `h.iloc[:-20]` — the bars BEFORE the most recent 20. R2 represents the *prior* 52-week ceiling, genuinely separate from R1's short-term swing. Same for `sup2` (prior 52-week low). Stocks with < 80 days of history fall back to NaN → cell renders `"—"` via the standard `_g` default.

**v12.6 follow-up:** v12.5 production audit found 86 of 99 stocks STILL showing `R1 == R2` even though the v12.4 patch was demonstrably running (78 % of stocks had 52W High > R2 by ≥5 %, the post-patch signature). Root cause: for stocks bouncing in a narrow range for 9+ months (52W high happened earlier than the 252-day prior window), the rolling-252 max over `prior_h` happens to equal the recent 20-day max. Mathematically correct, visually unhelpful. v12.6 adds a tolerance check: if `|R1-R2|/R1 < 0.5 %`, R2 falls back to NaN → renders `"—"`. The user reads "no prior ceiling distinct from the recent swing high — treat R1 as both T1 and T2/T3", which is the honest signal the data is conveying.

**Why this matters for traders:**
- **R1 (20d high)**: nearest swing ceiling — Target 1 territory
- **R2 (prior 52w high, excludes last 20d)**: major supply zone — Target 2/3 and breakout watch-level. When CMP is breaking above R2, the breakout has cleared the older 52-week supply.

### B. Pro / FII / DII QoQ Δ — placement fix

> **Replaced in v17.24:** all ownership changes now come from `analysis/ownership_change.py` — promoter from two NSE filings, FII from two Yahoo figures 80–130 days apart, pledge direction after today's pledge is loaded. The text below is history.

**Before v10.9:** `_qoq()` ran in Section 3 before shareholding DB enrichment in Section 5. `stock['promoter_pct']` was still 0 at QoQ computation time, producing `delta = 0 − 62.27 = −62.27` for 81/84 stocks.

**After v10.9:** Added a **Section 5A.4 QoQ recompute block** that runs AFTER Section 5 enrichment. Uses real current values. Falls back to `"—"` when the `shareholding` table lacks ≥90-day-old history (honest display).

### C. Div Yield = 0 → "—"

**Before v10.9:** Non-dividend stocks showed `Div Yield % = 0`, indistinguishable from a rare genuine 0% yield.

**After v10.9:** Non-dividend stocks display `"—"`. The downstream failsafe at master_funnel line ~1668 was guarded against `float("—")` crash.

---

# PART 5 — What Hasn't Changed

These core pieces of the scoring system are unchanged from v10.0 (Session 24):

- **Proportions 35 : 30 : 15 : 10** of the four parts (sentiment is added around its neutral value since v17.28)
- **Which signals make sentiment count**
- **Spike bonus fundamental gate** — in the code, not live (see Stage B note)
- **Early Mover bonus** — still +5 at EE ≥ 50
- **Anti-trigger penalty** — still −10 on risk flag
- **MoS score adjustment** — same tiers from `fair_value_engine`
- **Cap-aware thresholds** — still LARGE 60 / MID 63 / SMALL 66 / MICRO 70
- **OVERVALUED verdict** — same MoS gate logic
- **Confidence dots** — same distance-from-threshold rule

### What v10.13 specifically changed (vs the funnel docs pre-v10.13)

| Aspect | Pre-v10.13 | Post-v10.13 |
|---|---|---|
| Stage 3 vol-avg lookups | ~1,500 per-row SQL round-trips | **1 batched windowed SQL** (107× faster) |
| Override rules active | O1 + O2 + O3 only | **O1 + O2 + O3 + O4 + O5** |
| Long-tail coverage | Stocks dropped off ranking were forgotten | **Re-checked ≥7 days via O5** |
| Score-deterioration detection | Dormant (column never populated) | **Active** (column populated from `latest_analysis_results`) |
| Gemini quota per run | ~100% of 100 stocks called | **~90-92%** (AVOID stocks skipped) |
| First-run behavior | — | **Identical to pre-v10.13** (empty prior map → no columns → O4/O5 no-op) |
| Stage 1/Stage 2 logic | Unchanged | Unchanged |
| Priority score formula | Unchanged | Unchanged |
| Cap mix constraints | Unchanged | Unchanged |
| Stage A/B/C/D scoring logic | Unchanged | Unchanged |

v10.9 added **one new stage** (forensic quality adj) between Stage B and Stage D. v10.13 didn't change any weights, thresholds, or formulas — only activated dormant code and batched DB calls.

### What v10.14 specifically changed

v10.14 is a **pure display-layer cleanup** — no scoring logic, no verdict logic, no filter logic touched.

| Aspect | Pre-v10.14 | Post-v10.14 |
|---|---|---|
| `_safe_cagr()` return range | Unbounded (could produce 10,000%+ on tiny bases) | **Clamped to [−500%, +500%]** |
| `rev_yoy` / `pat_yoy` from yfinance | Unbounded (RVHL showed 14,183%) | **Clamped to [−500, +500]** at ingest |
| GROWTH tooltips | Terse one-liners | **Full source attribution + TTM-vs-FY clarification + cap note** |
| GROWTH glossary coverage | 3 partial + 7 legacy-duplicate entries | **10 complete entries** (deduplicated) |
| Stage 1/2/3 logic | Unchanged | Unchanged |
| Scoring / verdict / Gold filter | Unchanged | Unchanged |
| Forensic quality adjustment | Unchanged | Unchanged |
| v10.13 FIX #1/#2/#3 | — | Preserved intact |

**Why the ±500% clamp matters:** CAGR math `(v_new / v_old)^(1/n) − 1` is mathematically undefined as v_old → 0. yfinance's quarterly/annual income statements occasionally report near-zero prior-period values for micro-caps (₹0.13 Cr revenues, ₹0.86 Cr EBITDA). The formula technically produces "correct" numbers (10,000%+) but they carry no investment signal — it's arithmetic noise from a rounding-boundary denominator. Clamping at ±500% preserves every real growth story (500% annualised over 3 years is already an exceptional compounder) while filtering the math artefacts.

**Why two different YoY fields that can disagree:** `Rev YoY %` / `PAT YoY %` come from yfinance's `.info["revenueGrowth"]` and `.info["earningsGrowth"]` — these are **rolling trailing-twelve-month** (TTM) growth figures. `Rev CAGR 1Y %` and `PAT CAGR 1Y %` come from the annual income statement — these are **discrete fiscal-year** growth figures. For a company mid-year with a strong/weak recent quarter, these two measurements capture different truths. v10.14 tooltips now explain this — pre-v10.14, a user seeing Rev YoY = 145 and Rev CAGR 1Y = 20 might have assumed one was wrong.

### What v10.15 specifically changed

v10.15 is another **pure display-layer cleanup** — extending v10.14's clamp discipline to four more sections and fixing one field-type bug. No scoring logic, no verdict logic, no filter logic touched.

| Aspect | Pre-v10.15 | Post-v10.15 |
|---|---|---|
| ROE % / ROA % storage | Quoted strings `'12.47'` (Excel text) | **Floats** `12.47` — sort/filter/formatting work |
| NPM Q1/Q2/Q3 clamp | Unbounded (EMAMIREAL −845%) | **±500%** — tiny-revenue noise filtered |
| CCC Days clamp | Unbounded + `rev.get(.., 1)` fallback | **±500 days**, rev<₹0.1 Cr short-circuits to 0 |
| P/E TTM / EV/EBITDA / P/B / P/S | Unbounded (AMAGI 1,981) | **±1000** via `_yf_ratio()` *(superseded by v10.16 — now "—" display at threshold 500)* |
| PEG Ratio | Unbounded | **±100** (tighter — PEG > 100 is pure noise) *(superseded by v10.16 — now "—" display at threshold 50)* |
| Pro QoQ Δ display | `0` for 83/86 stocks indistinguishably | **`"—"`** when no real delta computable |
| Pledge % / DII % display | `0` silently (free-tier unavailable) | **`"—"`** — honest about "unknown" |
| Downstream numeric guards | Would crash `'>' on str/int` if pledge became "—" | **Defensive coerce** via `float(str(v or 0).replace("—","0"))` |
| Stage 1 / Stage 2 / Stage 3 | Unchanged | Unchanged |
| Scoring / verdict / Gold filter | Unchanged | Unchanged |
| v10.14 GROWTH clamps | — | Preserved intact |
| v10.13 Stage 3 fixes | — | Preserved intact |

**Why honest "—" instead of silent 0 for Pledge %/DII %:** Free-tier Indian-market data has known structural gaps. Pledge data lives only in BSE corporate filings (no free API). DII % requires the NSE corp-info JSON API which is commonly blocked on cloud IPs (GitHub Actions runs). Storing these as 0 makes "structurally unknown" indistinguishable from "measured zero" — a user glancing at the Excel couldn't tell which stocks genuinely had no pledge and which simply hadn't been measurable. Displaying `"—"` makes the limitation visible. If a paid data source is added later, real zeros will display as 0 naturally.

**Why Pro QoQ Δ specifically showed 0 for 83/86 stocks:** The shareholding table's backfill writes a literal `promoter_qoq = 0.0` as the default when yfinance can't supply real QoQ (which it never can — it's not in the `.info` dict). Section 5A.4's post-recompute cleanup had a threshold `abs(old_value) > 10` that only caught "obvious bug values" (large numbers from the old `-current` v10.4 bug) — the literal 0 slipped through. v10.15 removes that threshold: any residual number when the recompute produces `"—"` is cleaned to `"—"`. Three states are now clearly distinguished: real computed number (genuine delta, may be 0 if truly no change), absence of real number → `"—"`.

**The tiny-base pattern unified across v10.14 + v10.15 + v10.16:** Every clamp in these releases addresses the same mathematical issue: when a denominator approaches zero, the resulting ratio approaches infinity but carries zero signal. CAGR with v_old near 0 (v10.14), NPM with rev near 0 (v10.15), CCC with rev near 0 (v10.15), PE with EPS near 0 (v10.15 → v10.16), EV/EBITDA with EBITDA near 0 (v10.15 → v10.16). The thresholds differ by field type (500% for margins/growth, 500 days for CCC, 500 for valuation ratios, 50 for PEG) but the philosophy is the same: preserve every plausible real extreme, filter the arithmetic noise. v10.16 further refined the valuation clamps from "numeric cap" to **honest `"—"` display** — because a clamped number like 1000 could be misread as "this stock is 1000× overvalued" when it actually means "valuation not meaningful here".

### What v10.16 specifically changed

Direct follow-up to v10.15 FIX #4 after user feedback on production Excel. User correctly flagged that the ±1000 clamp made AMAGI's raw PE of 1,981 display as **1000** in the Excel — which could mislead readers into thinking "this stock is valued at 1000× earnings" when the actual meaning is "earnings ≈ 0, P/E not meaningful".

| Aspect | v10.15 behaviour | v10.16 behaviour |
|---|---|---|
| **P/E, P/B, P/S, EV/EBITDA display** | Clamped to 1000 (Excel shows 1000) | `"—"` when raw ≥ 500 (honest display) |
| **PEG display** | Clamped to 100 | `"—"` when raw ≥ 50 |
| **DB-layer cap** | ±1000 (PEG ±100) | ±500 (PEG ±50) |
| **PE scoring bucket (pe_num ≥ 500)** | `−8` penalty (treated as "expensive") | **NEUTRAL** — no penalty, recognized as "unknown" |
| **Real valuations (PE 0-499)** | Unchanged | Unchanged |
| **v7 `apply_section_3A_valuation` PE read** | Would crash `TypeError` if pe="—" | Defensive `_pe_num()` coerce |

**Why change the scoring for clamped PE?** Pre-v10.16, a stock like AMAGI with near-zero EPS had its PE clamped to 1000, which then hit the `_pe_f > 60` branch and got a −8 penalty in fundamental_score. But that penalty was **logically wrong** — the stock's valuation is *unknown* because the denominator is noise, not because the stock is *expensive*. Those are two very different things.

v10.16 adds a new top-priority branch:
```python
if _pe_f >= 500:
    pass  # clamped noise → NEUTRAL (v10.16)
elif 0 < _pe_f <= 20:  _fs += 12
elif 0 < _pe_f <= 40:  _fs += 7
elif _pe_f > 60:       _fs -= 8   # real expensive (60-499) still penalized
```

Real expensive stocks in the PE 60-499 range (e.g., a growth stock at PE=80) still correctly receive the −8 penalty. Only the clamped-noise cases get neutral treatment — which is the honest thing to do when you don't actually know the valuation.

**Three display states for valuation ratios now clearly distinguished:**
- **Real number in normal range** — measurable, meaningful valuation
- **Real number in high range** (PE 60-499) — measurable, genuinely expensive
- **`"—"`** (raw ≥ 500) — denominator near zero, valuation not meaningful

**Why not just drop the DB clamp entirely?** SQLite `REAL` columns don't cleanly hold strings — writing `"—"` into a numeric column would coerce to 0 or cause type confusion. So the DB keeps a clean numeric (capped at the display threshold for hygiene) and the display layer converts to `"—"` at Excel-generation time. This also means scoring code that reads `pe_num` (numeric key) never sees `"—"` and works without defensive coercion, except at the v7_analysis_engine site which reads `pe` (display key).

**Architectural summary:**
- `pe` key = display value, may be `"—"`, used only for Excel output
- `pe_num` key = scoring value, always numeric (0 or clamped at 500 max), used by all scoring code
- Separation clean and intentional — same pattern already used for `roe` vs `roe_num`, `de_ratio` vs `de_ratio_num`

**Downstream safe-guards added in v10.16:**

Full audit of every reader of the 11 dash-capable fields (v10.15 pledge_pct, dii_pct, promoter_qoq, fii_qoq, dii_qoq + v10.16 pe, pb, ps, ev_ebitda, peg + roe, roa from v10.15 FIX #1) across the entire codebase identified 2 additional sites that needed defensive coercion:

1. **`analysis/v7_analysis_engine.py::apply_section_3A_valuation`** (line ~26) — direct `pe < (pe_5yr * 0.85)` comparison would crash `TypeError` on `pe="—"`. Fixed with local `_pe_num()` helper.

2. **`analysis/bs_engine.py::analyze_bs_health`** (line ~45) — direct `current_bs.get('roe', 0) < prev_bs_4q.get('roe', 0)` would crash on `roe="—"` (which v10.15 FIX #1 can produce when neither direct nor derivable ROE available). Fixed with local `_roe_num()` helper.

3. **`reporting/excel_generator.py::_is_exceptional_neutral`** (line ~1371, *removed in v12.0*) — `float(row.get("pe_num", row.get("pe", 99)) or 99)` would crash `ValueError` in edge case where `pe_num` absent and fallback reached `pe="—"`. v10.16 fixed with local `_fs()` coerce helper applied to all 5 fields (roe, pe, mos_pct, technical_score, composite_score). **v12.0 update:** the `_is_exceptional_neutral` function and the filter that called it have been removed entirely — Stage 3's `priority_ranker.get_top_100_candidates` is now the single quality gate, and the Excel layer no longer drops NEUTRAL rows. See v12.0 release section in `readme.md` for context.

**Already-safe sites confirmed during audit (no change needed):**
- `analysis/scoring_engine.py::_nonzero_qoq` — already does `replace("—", "0")` + `try/except`
- `analysis/fundamental_engine.py::_n` — already does `in (None, "", "—", "--", "N/A")` check
- `analysis/spike_screener.py::_safe_num` — already does explicit `"—"` check (v10.10)
- `analysis/fair_value_engine.py` — uses `_sf()` + `> 0` gate for `pb` / `ev_ebitda`
- `analysis/ownership_tracker.py::_pledge_num` — v10.15 defensive helper
- `analysis/v7_analysis_engine.py::apply_section_3H_guards` — v10.15 `_pledge_val` coerce
- `analysis/forensics_engine.py` — doesn't read the dash-capable valuation fields
- `database/data_bridge.py` — reads from SQLite REAL columns, never sees string `"—"`

**Integration test coverage:** 198/198 tests pass across 27 test groups — includes behavioural-equivalence verification (display "—" does not change composite score when pe_num identical), boundary conditions at 499/500/501 (PEG 49/50), 6-shape defensive-coerce stress tests on v7/bs/spike/ownership modules, and full v10.12/v10.13/v10.14/v10.15 regression.

Zero behavioural change for stocks with real valuations; arithmetic-noise outliers now displayed and scored honestly.

---

# PART 6 — Where to Look in the Code

| Logic | File | Function / Section |
|---|---|---|
| **Stage 1 (structural filter)** | `screening/pre_screener.py` | `stage_1_filter` (lines 20–133) |
| **Stage 2 (quality score /35)** | `screening/pre_screener.py` | `stage_2_fundamental_scorer` (lines 138–228) |
| **Stage 3 (priority ranker)** | `screening/priority_ranker.py` | `calculate_priority_score` + `get_top_candidates` |
| **Batch vol-avg helper** (v10.13) | `database/data_bridge.py` | `get_20d_avg_vol_batch` |
| **Prior-analysis map** (v10.13) | `database/data_bridge.py` | `get_prior_analysis_map` |
| **AVOID AI-skip** (v10.13) | `master_funnel.py` | Section 7/8 pre-filter (around line 2580) |
| Composite score computation | `analysis/scoring_engine.py` | `calculate_composite_score` |
| Stage A base weights | `analysis/scoring_engine.py` | Lines 67–114 |
| Stage B adjustments | `analysis/scoring_engine.py` | Lines 116–138 |
| Stage C forensic adj (v10.9) | `analysis/scoring_engine.py` | Lines 140–205 |
| Stage D verdict derivation | `analysis/scoring_engine.py` | `_get_verdict_with_confidence` |
| Sub-score computation | `master_funnel.py` | Section 6 scoring loop |
| MoS adjustment source | `analysis/fair_value_engine.py` | `score_adjustment` in return dict (lines 200–207) |
| Altman Z calculation | `analysis/forensics_engine.py` | `calculate_altman_z` |
| Earn Quality bucketing | `analysis/forensics_engine.py` | Lines 378–388 (HIGH/LOW/MODERATE) |
| ND/EBITDA calculation | `analysis/forensics_engine.py` | Lines 340–355 |
| Int Coverage calculation | `analysis/forensics_engine.py` | Lines 357–362 |

---

# PART 7 — Where This Is Documented for End Users

Every piece of the logic above is documented in multiple user-facing layers:

1. **Score /100 cell tooltip** — complete forensic threshold table inline
2. **Verdict cell tooltip** — notes the forensic gate + references Score tooltip
3. **SCORES group-header tooltip** (merged cell at row 3) — mentions forensic adj
4. **Tooltip Reference sheet** (last Excel tab) — auto-built from TIPS dict
5. **Glossary sheet** — entries for Support/Resist 1/2 explain 20d vs 52w
6. **CLAUDE.md Section 6** (AI context file) — full v10.9 + v10.13 specification
7. **CLAUDE.md Section 14** — all forensic constants + Stage 3 constants (`FORENSIC_ALTMAN_Z_SAFE`, `O5_DAYS_SINCE_MIN`, etc.)
8. **CLAUDE.md Section 15** — version history for v10.9, v10.11, v10.12, v10.13

A user hovering over the **Score /100** or **Verdict** column headers sees exactly the thresholds and caps — no need to dig into source code.

---

**Document version:** reflects code as of v12.5 (quality-of-life fixes). Scoring logic (Parts 2-3) unchanged since v10.9 except for v10.16 PE-scoring-neutrality-for-clamped-values addition. Funnel (Part 1) last changed in v10.13. v10.14 added GROWTH field clamps + tooltips. v10.15 extended clamp discipline to PROFITABILITY/FIN-HEALTH/VALUATION/SHAREHOLDING + fixed ROE/ROA numeric storage + honest "—" display for Pledge%/DII%/QoQ. v10.16 replaced v10.15's numeric clamp for valuation ratios with honest "—" display (raw ≥ 500 / PEG ≥ 50) and added scoring neutrality for clamped PE (pe_num ≥ 500 = neutral, not penalized). v11.0.1 corrected EE threshold from ≥70 to ≥50 in daily report and Section D rotation_stage matching. v11.0.2 added 4 features: allowlist auto-add (A1), allowlist auto-prune (A2), chronic-AVOID demotion (B), turnaround flag (C). v12.0 added BSE bhavcopy 3-tier Cloudflare-resilient cascade (bse → cloudscraper → curl_cffi) in `master_funnel._bse_bhav` and removed the silent NEUTRAL filter in `ExcelGeneratorV6.__init__` so Stage 3 is now the single quality gate. **v12.1** is a reconciler hotfix preventing the empty-ISIN Cartesian-merge false positive that surfaced once v12.0 restored real BSE data: empty-ISIN rows now default to NSE_ONLY/BSE_ONLY instead of being incorrectly tagged DUAL_LISTED via symbol-match. **v12.4** ships four production-blocker fixes: (1) header-demotion threshold raised from ≥1 row to ≥30 % of rows so sparse columns (Pro QoQ Δ, FII QoQ Δ) correctly stay red; (2) Resist 2 / Support 2 now compute over bars BEFORE the most recent 20, fixing the 87.9 % R1==R2 collapse on fresh breakouts that the v10.9 attempt missed; (3) profitability values (NPM / ROA / Gross / EBITDA margins) clamped to ±100 % with display + numeric guards, eliminating six rows of impossible >100 % margins; (4) all user-facing strings switched from "Anthropic API credits" / "Claude AI" to "Gemini API credits" / "Gemini AI" to match the actual provider (DB column names `last_claude_score`, `claude_analysed` deliberately preserved to avoid a schema migration). Locked behind 41 new regression tests (Group 53 in `test_v11.0.2_full_withdummies.py`). Zero DB schema change, zero scoring behaviour change beyond the bounded inputs to roe_num/gm_num/nm_num. **v12.5** ships six quality-of-life fixes: (1) MoS Label gets a trailing `*` when the FV engine clips CFV at 3× CMP (new `cfv_capped` flag in fair_value_engine.py output, preserved by master_funnel through the label override); (2) Gold sheet uses the same coverage-based dynamic header demotion as Full Dashboard (`_GOLD_COV_MIN = 0.30`); (3) Gold column renamed `F-Score /9` → `Piotroski F /9` to match Full Dashboard, three orphaned doc entries cleaned up; (4) Early Mover dedup uses prefix-match (`_has_prefix(sigs, "EARLY MOVER")`) instead of exact-match — pre-fix the badge and the label were both appended for 8 stocks because they were different strings; (5) Altman Z clamped to `[0, 10]` in `forensics_engine.py` — Z>7 already signals exceptional safety, and ALIVUS 14.69 / GOPAL 17.27 / CPEDU 26.70 in production were unit-mismatch artefacts; (6) CCC Days renders `—` for finance-sector stocks (sector contains `financial`/`finance`/`bank`/`nbfc`/`insurance`/`housing finance`) — the metric is meaningless for them (TATACAP showed 7,739 days). Locked behind 30 new regression tests (Group 54). Issue #3 (0-vs-missing ambiguity) was investigated but deferred — root cause is SQL-layer `COALESCE(.., 0)` that destroys the distinction before data reaches Python. Issues #2, #4, #11, #14 remain as judgment calls awaiting product input. Zero DB schema change, zero scoring behaviour change. **v12.6** ships five final-round judgment-call fixes: (1) Resist 2 / Support 2 cells render `"—"` when the prior 252-day window's max is within 0.5 % of the recent 20-day max (new `_R2_TOLERANCE = 0.005` constant in `backfill_history.py`); v12.5 production showed 86 / 99 stocks with R1 == R2 due to legitimate post-patch behavior on stocks with narrow 9+ month trading ranges — the duplicate display gave traders no signal and is now an honest "no distinct prior ceiling" `"—"`; (2) `mos_label` is no longer set inside `fair_value_engine.get_composite_fair_value` — the engine's 7-bucket scheme was unreachable code because master_funnel always overwrote it with its own 6-bucket scheme; engine output now emits `cfv`, `mos_pct`, `cfv_capped`, `cfv_thin_models`, `n_models`, `score_adjustment`, `upside` only; (3) fair-value thin-model quality guard with `MIN_MODELS = 3` — when fewer than 3 of M1–M7 fired, `score_adjustment` is forced to 0 regardless of MoS magnitude, and a new `cfv_thin_models` flag is True; master_funnel appends `†` to MoS Label so users see the thin-evidence signal; this prevents thin-FV stocks from being promoted to BUY purely on a 1-or-2-model MoS bonus; (4) NPM column headers renamed `Q1 % / Q2 % / Q3 %` → `Q (latest) % / Q-1 % / Q-2 %` to fix the inverse-chronological confusion (Q1 was actually the LATEST quarter despite L→R reading order suggesting otherwise); DB column keys (`npm_q1`, `npm_q2`, `npm_q3`) deliberately preserved — display-only label change, zero scoring impact; (5) all four "no AI analysis" placeholder strings unified to `[AI <verb> — <reason>]` format (`[AI not yet generated — Analysis pending]`, `[AI skipped — verdict AVOID, ...]`, `[AI skipped — Gemini API quota exhausted (batch N), ...]`, `[AI unavailable — Gemini returned empty response ...]`) — distinct meanings preserved, format now consistent for grep / filtering. Locked behind 30 new regression tests (Group 55) for **475/475 total**. Issue #3 (0-vs-missing ambiguity) remains the only unresolved audit issue — deferred to a dedicated future release because the architectural rewrite (SQL `COALESCE` removal across multiple queries plus downstream `None`-handling refactor) is too risky to bundle with display-layer changes. Sanity check confirmed end-to-end scoring/verdict logic intact: full-FV stocks unchanged (composite=70.75, BUY); thin-FV stocks correctly NOT promoted (composite=48.26, NEUTRAL — was 60.26, BUY pre-fix); AVOID floor still working; cap-tier thresholds (LARGE/MID/SMALL/MICRO) unchanged.

---

**Document version:** reflects code as of v12.6.1 (backfill window bumped 365 → 400 calendar days for R2/S2 rolling-window headroom; no scoring/verdict logic change). Scoring logic (Parts 2-3) unchanged since v10.9 except for v10.16 PE-scoring-neutrality-for-clamped-values addition AND v12.6 thin-model FV guard. Funnel (Part 1) last changed in v10.13.

---

**Document version (October 2026):** funnel and scoring sections re-verified against the code at v17.19 — unchanged since v16.4. Stage counts updated from production logs. LLM, Gold-filter, trade-plan and outcome-tracking changes since v12.6.1 are summarised in the current-state note at the top.

**v17.26 (December 2026):** weights and thresholds unchanged; the inputs were corrected (units of D/E, ROE and margins, latest quarter, yearly sales, dividend yield). A figure that contradicts the stock's other figures is left out and not scored; an unknown D/E scores nothing, a real 0 scores as "no debt".

**v17.28 (January 2027):** sentiment (news, FII, promoter, insider, pledge) is added around its neutral value, so good signals only add points and bad ones only take them. The other weights, the thresholds and the Gold conditions are unchanged.

**v17.27 (January 2027):** weights, thresholds and Gold conditions unchanged. 300 stocks are analysed instead of 100. News is read for the first 100 and for the others only when they can still become a Gold pick; a stock whose news was not read is scored like one without news.

**v17.26.2 (December 2026):** weights and thresholds unchanged. P/E, P/B, P/S, market cap and yields are put at the close of the trading day instead of Yahoo's price at the moment of the fetch, so two runs for one day score alike.

**v17.26.1 (December 2026):** weights and thresholds unchanged. A technical figure that could not be computed (too few trading days) counts as neutral instead of 0, and P/B is put on the new number of shares after a split or bonus.
