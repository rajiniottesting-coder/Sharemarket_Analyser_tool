"""
priority_ranker.py
SECTION 0C — Stage 3 Priority Ranker (v7 FINAL)

Fixes:
- All key lookups lowercase (symbol, volume, delivery_pct, stage2_score)
- Override rules O1–O5 fully implemented
- Cap management: overrides fill first, remainder by priority score

v10.13 changes:
- Batch-fetch 20d avg vol via get_20d_avg_vol_batch (1 SQL vs ~1,500)
- Prior-analysis enrichment: populates last_claude_score + days_since_analysis
  from the latest_analysis_results table, which activates override rules O4
  (score deterioration) and O5 (7+ day expiry re-check) that were dormant.

v17.27: ANALYSE_N = 300 stocks are analysed a day (100 before). The Gold conditions
are unchanged; on 20 past reports only 8 had a stock that met them, and the ranking
below goes by volume, delivery and turnover, not by quality. The shares for large /
mid / small caps and for the overrides grow with the number. `in_core` marks the
stocks the old list of 100 would have held; they come first.
"""

import pandas as pd
from database.data_bridge import (
    get_20d_avg_vol,
    get_20d_avg_vol_batch,     # v10.13: batch lookup
    get_prior_analysis_map,    # v10.13: O4/O5 activation
)


ANALYSE_N = 300        # stocks analysed per day
CORE_N = 100           # the first ones: news is read for all of them (see master_funnel 5A.6)
SHARE_LARGE, SHARE_MID, SHARE_SMALL_MICRO, SHARE_OVERRIDES = 0.20, 0.15, 0.65, 0.20   # at least / at least / at most / at most


def calculate_priority_score(row: dict, avg_vol_cache: dict = None) -> float:
    """
    SECTION 0C: Priority Score Formula (v2).
    P = (vol_spike×25) + (stage2_score/35×30) + (delivery_pct/100×20)
      + (cap_bonus×15) + (turnover_bonus×10)

    Changes from v1:
    - vol_spike weight reduced 40→25 (prevents ETF arb from dominating)
    - cap_bonus added: LARGE_CAP=15, MID_CAP=10, SMALL_CAP=5, MICRO=0
    - turnover_bonus: rewards real liquidity (not just vol spike)
    - recency removed: always 0 so it added nothing

    v10.13: avg_vol_cache (optional dict) lets callers pass pre-fetched
    20-day averages, avoiding per-row SQLite round-trips. When None, falls
    back to the per-symbol lookup for backward compat with any direct caller.
    """
    # 1. Volume Spike Ratio (capped at 5× — was 10×)
    current_vol = float(row.get("volume", 0) or 0)
    symbol      = str(row.get("symbol", row.get("final_symbol", "")) or "")

    if avg_vol_cache is not None:
        avg_vol = float(avg_vol_cache.get(symbol, 0) or 0)
    else:
        avg_vol = get_20d_avg_vol(symbol) if symbol else 0

    if avg_vol > 0 and current_vol > 0:
        vol_spike_ratio = min(current_vol / avg_vol, 5)  # cap at 5× not 10×
    else:
        vol_spike_ratio = 1.0

    vol_component = (vol_spike_ratio / 5) * 25

    # 2. Stage 2 Quality Score (0–35)
    s2_score       = float(row.get("stage2_score", 0) or 0)
    fund_component = (s2_score / 35) * 30

    # 3. Delivery Percentage
    delivery        = float(row.get("delivery_pct", 0) or 0)
    deliv_component = (min(delivery, 100) / 100) * 20

    # 4. Cap Category Bonus — ensures large/mid caps are not crowded out
    cap = str(row.get("cap_category", "") or "").upper()
    if   "LARGE" in cap: cap_bonus = 1.0
    elif "MID"   in cap: cap_bonus = 0.67
    elif "SMALL" in cap: cap_bonus = 0.33
    else:                cap_bonus = 0.0   # MICRO or unknown
    cap_component = cap_bonus * 15

    # 5. Turnover Bonus — rewards real liquidity depth
    turnover = float(row.get("turnover", 0) or 0)
    if   turnover >= 50_000_000:  t_bonus = 1.0   # ≥₹5 Cr
    elif turnover >= 10_000_000:  t_bonus = 0.6   # ≥₹1 Cr
    elif turnover >=  1_000_000:  t_bonus = 0.3   # ≥₹10L
    else:                         t_bonus = 0.0
    turnover_component = t_bonus * 10

    total = vol_component + fund_component + deliv_component + cap_component + turnover_component

    # v11.0.2 — Feature B: Chronic-AVOID demotion.
    # When a stock has been verdict=AVOID for 2+ consecutive runs (per the
    # consecutive_avoid_quarters streak in latest_analysis_results), subtract
    # 15 points from priority_score. This prevents chronic-distress stocks
    # from consuming Stage-3 analysis budget every day.
    #
    # IMPORTANT: this does NOT affect exchange_tag or any quality field —
    # the stock is still tagged correctly and still gets analysed if any
    # override (O1 watchlist / O3 spike / O5 expiry) fires. We're only
    # adjusting where it sits in the ranked queue.
    try:
        avoid_streak = int(row.get("consecutive_avoid_quarters") or 0)
    except (ValueError, TypeError):
        avoid_streak = 0
    if avoid_streak >= 2:
        total -= 15.0

    return round(total, 2)


def _cap_tier(c) -> str:
    c = str(c or "").upper()
    return "LARGE" if "LARGE" in c else "MID" if "MID" in c else "SMALL" if "SMALL" in c else "MICRO"


def _select(df: pd.DataFrame, overrides: list, n: int) -> list:
    """Index labels of the n stocks to analyse, in order: overrides (at most
    SHARE_OVERRIDES), the best large and mid caps, then by priority score with at
    most SHARE_SMALL_MICRO small and micro caps."""
    forced = overrides[:int(n * SHARE_OVERRIDES)]
    ranked = df.drop(index=forced).sort_values("priority_score", ascending=False, kind="stable")
    room = n - len(forced)
    if "cap_category" not in df.columns:              # not known yet: by priority only
        return forced + list(ranked.index[:room])
    tier = ranked["cap_category"].map(_cap_tier)
    sure = list(ranked.index[tier == "LARGE"][:int(n * SHARE_LARGE)]) + list(ranked.index[tier == "MID"][:int(n * SHARE_MID)])
    fill, small, taken = [], 0, set(sure)
    for i, t in tier.items():
        if len(fill) >= room - len(sure):
            break
        if i in taken:
            continue
        if t in ("SMALL", "MICRO"):
            if small >= int(n * SHARE_SMALL_MICRO):
                continue
            small += 1
        fill.append(i)
    return (forced + sure + fill)[:n]


def get_top_candidates(df: pd.DataFrame, n: int = ANALYSE_N, run_date: str | None = None) -> pd.DataFrame:
    """
    SECTION 0C: Sort by Priority Score and select the n stocks to analyse.
    Applies all 5 override rules BEFORE ranking cut.

    Override rules (force into the list, at most SHARE_OVERRIDES of it):
    O1 — Personal watchlist stocks
    O2 — BSE/NSE announcement today
    O3 — Spike pre-trigger conditions met (vol > 3×, delivery > 60%)
    O4 — Score deterioration (last score ≥ 60, today's Stage2 < 15)
    O5 — Expiry: not analysed in 7+ days
    """
    if df is None or df.empty:
        print("⚠️  Stage 3: empty input. Returning empty DataFrame.")
        return pd.DataFrame()

    df = df.copy()

    # ── v10.13: batch-fetch 20d avg vol + prior analysis data ───────────────
    # Before v10.13 each get_20d_avg_vol() call opened a new SQLite connection;
    # for 1,500 Stage-2 survivors that's 1,500 round-trips. Now: one windowed
    # SQL query fetches all averages up-front. Typical savings: 3-5 seconds.
    _all_syms_for_batch = df.get("symbol", pd.Series(dtype=str)).astype(str).tolist()
    _avg_vol_cache = get_20d_avg_vol_batch(_all_syms_for_batch)

    # Prior-analysis enrichment: activates O4 (score deterioration) and O5
    # (7+ day expiry re-check). On first-ever run, map is empty and both
    # overrides simply don't fire — behavior identical to pre-v10.13.
    # v11.0.2: also surfaces consecutive_avoid_quarters and
    # consecutive_recovery_quarters used by feature B (chronic-AVOID demotion)
    # and feature C (turnaround flag).
    # v17.27: as it stood before this trading day. With room for 60 overrides O5 gets
    # places; a second run for the day saw the stocks of the first as "just analysed"
    # and took others instead.
    _prior_map = get_prior_analysis_map(run_date=run_date)
    if _prior_map:
        def _prior_col(col_name, default):
            return df["symbol"].astype(str).map(
                lambda s: _prior_map.get(s, {}).get(col_name, default)
            )
        df["last_claude_score"]               = _prior_col("last_score",   0.0)
        df["last_claude_verdict"]             = _prior_col("last_verdict", "")
        df["days_since_analysis"]             = _prior_col("days_since",   99)
        df["consecutive_avoid_quarters"]      = _prior_col("consecutive_avoid_quarters", 0)
        df["consecutive_recovery_quarters"]   = _prior_col("consecutive_recovery_quarters", 0)
        print(f"   📚 Prior-analysis map loaded: {len(_prior_map)} symbols")

    # ── Compute priority scores (pass cache to avoid per-row SQL) ─────────────
    df["priority_score"] = df.apply(
        lambda row: calculate_priority_score(row.to_dict(), avg_vol_cache=_avg_vol_cache),
        axis=1,
    )
    # One row per symbol (the better one), and index labels that stand for one row each.
    df = (df.reset_index(drop=True).sort_values("priority_score", ascending=False, kind="stable")
            .drop_duplicates(subset=["symbol"]).sort_index())

    # ── Identify override stocks ──────────────────────────────────────────────
    def _get_vol_ratio(row):
        """v10.13: uses pre-fetched cache instead of per-symbol SQL."""
        vol = float(row.get("volume", 0) or 0)
        sym = str(row.get("symbol", "") or "")
        avg = float(_avg_vol_cache.get(sym, 0) or 0)
        return (vol / avg) if avg > 0 else 1.0

    # O1: Watchlist
    o1_mask = df.get("watchlist_override", pd.Series([False] * len(df), index=df.index))
    if isinstance(o1_mask, pd.Series):
        o1_mask = o1_mask.fillna(False).astype(bool)
    else:
        o1_mask = pd.Series([False] * len(df), index=df.index)

    # O2: BSE/NSE announcement today
    o2_col = "announcement_today"
    o2_mask = (df[o2_col].fillna(False).astype(bool)
               if o2_col in df.columns
               else pd.Series([False] * len(df), index=df.index))

    # O3: Spike pre-trigger (vol > 3×, delivery > 60%)
    vol_ratios = df.apply(lambda r: _get_vol_ratio(r.to_dict()), axis=1)
    delivery_col = "delivery_pct"
    delivery_vals = (df[delivery_col].fillna(0).astype(float)
                     if delivery_col in df.columns
                     else pd.Series([0.0] * len(df), index=df.index))
    o3_mask = (vol_ratios >= 3.0) & (delivery_vals >= 60.0)

    # O4: Score deterioration — v10.13 activated now that last_claude_score
    #     is populated from latest_analysis_results.
    #     Triggers when: previous composite ≥ 60 (was BUY/WATCHLIST material)
    #     AND today's Stage 2 < 15 (significant quality drop today).
    last_score_col = "last_claude_score"
    if last_score_col in df.columns:
        o4_mask = (
            (df[last_score_col].fillna(0).astype(float) >= 60) &
            (df["stage2_score"].fillna(0).astype(float) < 15)
        )
    else:
        o4_mask = pd.Series([False] * len(df), index=df.index)

    # O5: Expiry re-check — v10.13 activated now that days_since_analysis
    #     is populated from latest_analysis_results.
    #     Triggers on stocks that PREVIOUSLY passed Stage 3 (exist in the
    #     table) AND haven't been re-analysed in ≥7 days. This catches
    #     stocks that dropped off the priority ranking but deserve periodic
    #     re-check — prevents long-tail stocks from being abandoned.
    #     Guarded: only fires when stock has history (days_since < 99 sentinel).
    if "days_since_analysis" in df.columns:
        _dsa = df["days_since_analysis"].fillna(99).astype(float)
        o5_mask = (_dsa >= 7) & (_dsa < 99)
    else:
        o5_mask = pd.Series([False] * len(df), index=df.index)

    # Overrides, deduplicated in priority order: O1 > O2 > O3 > O4 > O5
    ordered_overrides = list(dict.fromkeys(
        idx for mask in (o1_mask, o2_mask, o3_mask, o4_mask, o5_mask) for idx in df[mask].index))

    # ── Assemble the list ─────────────────────────────────────────────────────
    # The stocks a list of CORE_N would hold come first (if Yahoo slows a long run
    # down, they already have their figures), then the rest.
    core = _select(df, ordered_overrides, min(CORE_N, n))
    _in = set(core)
    top = df.loc[core + [i for i in _select(df, ordered_overrides, n) if i not in _in][:n - len(core)]].reset_index(drop=True)
    top["in_core"] = [k < len(core) for k in range(len(top))]
    n_over = min(len(ordered_overrides), int(n * SHARE_OVERRIDES))
    if "cap_category" in top.columns:
        _t = top["cap_category"].map(_cap_tier)
        n_large, n_mid = int((_t == "LARGE").sum()), int((_t == "MID").sum())
        print(f"   Cap mix: LARGE={n_large}, MID={n_mid}, SMALL/MICRO={len(top) - n_large - n_mid}")

    # Add stage 3 rank column
    top["stage3_rank"] = range(1, len(top) + 1)

    # Generate a human-readable selection reason for each stock
    # This feeds directly into the AI analyst prompt for Block H rationale
    def _reason(row):
        parts = []
        cap   = str(row.get("cap_category", "") or "")
        deliv = float(row.get("delivery_pct", 0) or 0)
        vol   = float(row.get("vol_ratio",   1.0) or 1.0)
        to    = float(row.get("turnover",      0) or 0)
        s2    = float(row.get("stage2_score",   0) or 0)
        sym   = str(row.get("symbol", ""))

        if "LARGE" in cap.upper(): parts.append("Large-cap institutional quality")
        elif "MID" in cap.upper(): parts.append("Mid-cap growth potential")
        else:                      parts.append("Small/micro-cap high-growth candidate")

        if deliv >= 75: parts.append(f"very high institutional delivery {deliv:.0f}%")
        elif deliv >= 60: parts.append(f"strong institutional delivery {deliv:.0f}%")

        if vol >= 3.0: parts.append(f"significant volume surge {vol:.1f}× avg")
        elif vol >= 2.0: parts.append(f"elevated volume {vol:.1f}× avg")

        if to >= 500_000_000: parts.append("top-tier market liquidity (>₹50Cr turnover)")
        elif to >= 100_000_000: parts.append("strong market liquidity (>₹10Cr turnover)")

        if s2 >= 30: parts.append("highest quality score in Stage 2")
        elif s2 >= 25: parts.append("solid Stage 2 quality score")

        return "; ".join(parts) if parts else "Passed all quality filters"

    top["selection_reason"] = top.apply(
        lambda r: _reason(r.to_dict()), axis=1)

    # ── Verdict-priority sort ─────────────────────────────────────────────────
    # Sort so Excel shows: BUY first → WATCHLIST → NEUTRAL → AVOID
    # Within each verdict tier: highest priority_score first
    # This ensures the user sees the best BUY stocks at the top
    VERDICT_ORDER = {"BUY": 0, "OVERVALUED": 1, "WATCHLIST": 2,
                     "NEUTRAL": 3, "AVOID": 4}
    if "verdict" in top.columns:
        top = top.copy()
        top["_vord"] = top["verdict"].apply(
            lambda v: VERDICT_ORDER.get(str(v), 2))
        top = top.sort_values(
            ["_vord", "priority_score"], ascending=[True, False]
        ).reset_index(drop=True)
        top.drop(columns=["_vord"], inplace=True, errors="ignore")
        # Re-assign rank after sort
        top["stage3_rank"] = range(1, len(top) + 1)

    # Summary log
    v_counts  = dict(top["verdict"].value_counts()) if "verdict" in top.columns else {}
    cap_short = {}
    if "cap_category" in top.columns:
        for c in top["cap_category"].fillna("?"):
            k = str(c).split()[0]; cap_short[k] = cap_short.get(k, 0) + 1

    # v17.22.5: verdicts are set later (Section 6 scoring), so at Stage 3 the
    # column is normally absent and the log printed "Verdicts: {}" every run.
    _v_txt = f"Verdicts: {v_counts} | " if v_counts else ""
    print(
        f"✅ Stage 3 Complete: {len(top)} stocks selected "
        f"(overrides={n_over}, ranked={len(top) - n_over}) | "
        f"{_v_txt}Caps: {cap_short}"
    )
    return top