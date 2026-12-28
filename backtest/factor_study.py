#!/usr/bin/env python3
"""Order-flow / volatility factor study (read-only).

Question: would order-flow and volatility measures, known at the close of day
t, have separated winners from losers across the whole NSE universe in
`daily_prices`?  Gold picks alone (about 50 closed) are too few to tell.

Everything below was FIXED BEFORE the first run, so the result is a test and
not a search:

  Universe   NSE rows, close >= 20, 20-day median turnover >= Rs 1 crore,
             20-day mean delivery >= 40 % (the pipeline's Stage 1 gate),
             ETFs / funds / index products excluded, >= 61 bars of history.
             The delivery gate applies only on days whose delivery history is
             stored; other days count for the price-only factors (the first run,
             28-Dec-2026, had delivery on 12 test dates only and proved nothing).
  Dates      every 5th trading day with a full forward window.
  Entry      NEXT day's open (the first price a reader of the report can get).
  Exit       stop = 3 x ATR-14 %, clamped to 4.5-15 %; Target = 1.5 x stop;
             a stop beats the Target on the same bar; gaps fill at the open;
             otherwise the close of the 21st bar.
  Cost       0.25 % per round trip.
  Pass rule  a factor passes only if, in its predicted direction, ALL hold:
             discovery (first 60 % of dates, only windows that end before
             the holdout starts) Newey-West t >= 2.0,
             holdout (last 40 %) mean IC has the same sign with t >= 1.0, and
             the best fifth beats the whole universe on BOTH win % and net R
             in BOTH parts.

IC = rank correlation, per date, of the factor with the 20-day forward return.
Windows holding a one-day move beyond 25 % are dropped: daily_prices is not
adjusted for splits / bonuses.  Dropping them also removes a few real jumps.

No intraday or bid/ask data exists in the DB, so "order flow" here means
end-of-day proxies: delivered volume signed by where the close sits in the
day's range.

Usage: python3 backtest/factor_study.py --db market_data.db
           [--picks replay_results.csv] [--out factor_study]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ingestion.allowlist_maintainer import _is_fund_or_index  # noqa: E402

MIN_PRICE, MIN_TURNOVER, MIN_DELIVERY, MIN_BARS = 20.0, 1e7, 40.0, 61
STEP, FWD, HOLD, COST_PCT, SPLIT = 5, 20, 21, 0.25, 0.60
SL_MULT, SL_MIN, SL_MAX, RR, MAX_JUMP = 3.0, 4.5, 15.0, 1.5, 0.25
MIN_NAMES = 50

# name -> (group, predicted sign, description)
FACTORS = {
    "deliv_flow_20":  ("order flow", +1, "20-day delivered volume signed by close position in the day's range"),
    "deliv_flow_5":   ("order flow", +1, "same, last 5 days"),
    "volume_flow_20": ("order flow", +1, "same as deliv_flow_20 on all volume (Chaikin money flow)"),
    "deliv_qty_surge": ("order flow", +1, "delivered quantity, 5-day mean / 60-day mean"),
    "deliv_pct_change": ("order flow", +1, "delivery %, 5-day mean minus 60-day mean"),
    "volume_spike":   ("order flow", +1, "today's volume / 50-day mean (in the pipeline today)"),
    "illiquidity_20": ("order flow", -1, "Amihud: 20-day mean of |return| / turnover"),
    "atr_pct":        ("volatility", -1, "ATR-14 as % of close"),
    "real_vol_60":    ("volatility", -1, "60-day standard deviation of daily returns"),
    "vol_contraction": ("volatility", -1, "10-day / 60-day volatility"),
    "true_beta_60":   ("volatility", -1, "60-day regression beta to the universe's mean return"),
    "momentum_60_5":  ("price path", +1, "return from 60 to 5 days ago"),
    "reversal_5":     ("price path", -1, "last 5 days' return"),
    "near_high_120":  ("price path", +1, "close / highest high of the last 120 bars"),
}


# ── data ──────────────────────────────────────────────────────────────────────
def load_panel(db: str) -> dict:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        df = pd.read_sql(
            "SELECT symbol, date, open, high, low, close, volume, delivery_pct "
            "FROM daily_prices WHERE exchange='NSE' AND close > 0", conn)
        try:
            names = dict(conn.execute("SELECT symbol, company_name FROM symbol_master").fetchall())
        except sqlite3.Error:
            names = {}
    finally:
        conn.close()
    funds = {s for s in df["symbol"].unique() if _is_fund_or_index(s, names.get(s) or "")}
    df = df[~df["symbol"].isin(funds)].drop_duplicates(["symbol", "date"], keep="last")
    df["date"] = df["date"].astype(str).str[:10]
    panel = {c: df.pivot(index="date", columns="symbol", values=c).sort_index().astype(float)
             for c in ("open", "high", "low", "close", "volume", "delivery_pct")}
    panel["n_funds"] = len(funds)
    # A stored 0 means "not available" for delivery, and "no print" for O/H/L.
    for c in ("open", "high", "low", "delivery_pct"):
        panel[c] = panel[c].where(panel[c] > 0)
    return panel


def build_factors(p: dict) -> tuple[dict, pd.DataFrame, pd.DataFrame, pd.Series]:
    o, h, l, c, v, d = (p[k] for k in ("open", "high", "low", "close", "volume", "delivery_pct"))
    ret = c.pct_change(fill_method=None)
    rng = (h - l)
    clv = (((c - l) - (h - c)) / rng.where(rng > 0)).fillna(0.0).where(c.notna())
    dq = v * d / 100.0
    turn = c * v

    def roll(x, n, how="mean", frac=0.8):
        return getattr(x.rolling(n, min_periods=max(2, int(n * frac))), how)()

    prev = c.shift(1)
    tr = np.maximum(h - l, np.maximum((h - prev).abs(), (l - prev).abs()))
    atr = roll(tr, 14) / c * 100

    turnover20 = roll(turn, 20, "median")
    bars = c.notna().rolling(MIN_BARS, min_periods=1).sum()
    uni = (c >= MIN_PRICE) & (turnover20 >= MIN_TURNOVER) & (bars >= MIN_BARS * 0.95) & atr.notna()
    d20 = roll(d, 20)
    has_delivery = (d20.notna() & uni).sum(axis=1) >= 0.5 * uni.sum(axis=1)
    gate = (d20 >= MIN_DELIVERY).to_numpy() | ~has_delivery.to_numpy()[:, None]
    uni = uni & gate

    # Market = equal-weighted mean return of the PREVIOUS day's universe, clipped
    # so one unadjusted split cannot move it.
    mkt = ret.clip(-0.2, 0.2).where(uni.shift(1, fill_value=False)).mean(axis=1)
    r_c = ret.clip(-0.2, 0.2)
    m_df = pd.DataFrame({s: mkt for s in c.columns}).where(r_c.notna())
    cov = roll(r_c.mul(mkt, axis=0), 60) - roll(r_c, 60) * roll(m_df, 60)
    var = roll(m_df ** 2, 60) - roll(m_df, 60) ** 2

    f = {
        "deliv_flow_20": roll(clv * dq, 20, "sum") / roll(dq, 20, "sum"),
        "deliv_flow_5": roll(clv * dq, 5, "sum") / roll(dq, 5, "sum"),
        "volume_flow_20": roll(clv * v, 20, "sum") / roll(v, 20, "sum"),
        "deliv_qty_surge": roll(dq, 5) / roll(dq, 60),
        "deliv_pct_change": roll(d, 5) - roll(d, 60),
        "volume_spike": v / roll(v, 50),
        "illiquidity_20": roll(ret.abs() / turn.where(turn > 0), 20) * 1e9,
        "atr_pct": atr,
        "real_vol_60": roll(r_c, 60, "std"),
        "vol_contraction": roll(r_c, 10, "std") / roll(r_c, 60, "std"),
        "true_beta_60": cov / var.where(var > 0),
        "momentum_60_5": c.shift(5) / c.shift(60) - 1,
        "reversal_5": c / c.shift(5) - 1,
        "near_high_120": c / roll(h, 120, "max", 0.5),
    }
    assert set(f) == set(FACTORS)
    f = {k: x.replace([np.inf, -np.inf], np.nan) for k, x in f.items()}
    return f, uni, atr, mkt


# ── trade simulation ──────────────────────────────────────────────────────────
def simulate(p: dict, atr: pd.DataFrame, t: int, cols: np.ndarray) -> pd.DataFrame:
    """Every universe stock bought at the open of bar t+1. Returns net P&L % and R."""
    O, H, L, C = (p[k].to_numpy()[t + 1:t + 1 + HOLD, cols] for k in ("open", "high", "low", "close"))
    c0 = p["close"].to_numpy()[t, cols]
    sl = np.clip(atr.to_numpy()[t, cols] * SL_MULT, SL_MIN, SL_MAX)
    out = []
    for j in range(len(cols)):
        e = O[0, j]
        path = np.concatenate(([c0[j]], C[:, j]))
        path = path[~np.isnan(path)]
        jump = np.abs(path[1:] / path[:-1] - 1).max() if len(path) > 1 else 1.0
        if not e > 0 or jump > MAX_JUMP or len(path) < HOLD * 0.8:
            out.append((np.nan, np.nan, ""))
            continue
        stop, tgt, px, why = e * (1 - sl[j] / 100), e * (1 + RR * sl[j] / 100), path[-1], "TIME"
        for b in range(HOLD):
            if np.isnan(C[b, j]):
                continue
            op = O[b, j] if O[b, j] > 0 else C[b, j]
            lo = L[b, j] if L[b, j] > 0 else min(op, C[b, j])
            hi = H[b, j] if H[b, j] > 0 else max(op, C[b, j])
            if lo <= stop:
                px, why = min(op, stop), "SL"
                break
            if hi >= tgt:
                px, why = max(op, tgt), "TARGET"
                break
        pnl = (px / e - 1) * 100 - COST_PCT
        out.append((pnl, pnl / sl[j], why))
    return pd.DataFrame(out, columns=["pnl", "r", "why"], index=p["close"].columns[cols])


def nw_t(x, lags: int) -> float:
    """t-stat of the mean, Newey-West: 20-day returns sampled every 5 days overlap."""
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    n = len(x)
    if n < 4:
        return float("nan")
    e = x - x.mean()
    s = (e @ e) / n
    for k in range(1, min(lags, n - 1) + 1):
        s += 2 * (1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / n
    return float(x.mean() / np.sqrt(s / n)) if s > 0 else float("nan")


# ── study ─────────────────────────────────────────────────────────────────────
def run(p: dict, f: dict, uni: pd.DataFrame, atr: pd.DataFrame, mkt: pd.Series) -> pd.DataFrame:
    C = p["close"].to_numpy()
    U = uni.to_numpy()
    F = {k: x.to_numpy() for k, x in f.items()}
    rows = []
    mvol = (mkt.rolling(20, min_periods=15).std() * np.sqrt(252) * 100).to_numpy()
    mtrend = mkt.rolling(20, min_periods=15).sum().to_numpy() * 100
    for t in range(MIN_BARS - 1, len(C) - HOLD, STEP):
        cols = np.flatnonzero(U[t])
        if len(cols) < MIN_NAMES:
            continue
        sim = simulate(p, atr, t, cols)
        sim["fwd"] = np.where(sim["pnl"].notna(), C[t + FWD, cols] / C[t, cols] - 1, np.nan) * 100
        sim["t"], sim["date"] = t, p["close"].index[t]
        sim["mkt_vol"], sim["mkt_trend"] = mvol[t], mtrend[t]
        for k in FACTORS:
            sim[k] = F[k][t, cols]
        rows.append(sim[sim["pnl"].notna()].reset_index(names="symbol"))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def score_factors(obs: pd.DataFrame) -> pd.DataFrame:
    dates = sorted(obs["date"].unique())
    cut = dates[int(len(dates) * SPLIT)] if len(dates) > 4 else dates[-1]
    cut_t = int(obs.loc[obs["date"] == cut, "t"].iloc[0])   # discovery windows end before the holdout starts
    lags = int(np.ceil(FWD / STEP))
    out = []
    for k, (grp, sign, _) in FACTORS.items():
        rec = {"factor": k, "group": grp, "sign": sign}
        s = obs[["date", "t", "fwd", "pnl", "r", k]].dropna()
        good = True
        for part, sub in (("disc", s[s["t"] + HOLD < cut_t]), ("hold", s[s["t"] >= cut_t])):
            n = sub.groupby("date")["fwd"].transform("size")
            sub = sub[n >= MIN_NAMES]
            if sub.empty:
                good = False
                continue
            ic = sub.groupby("date")[[k, "fwd"]].apply(lambda g: g[k].rank().corr(g["fwd"].rank()))   # Spearman; pandas' own needs scipy, not installed on Actions
            ic = ic * sign
            pr = sub.groupby("date")[k].rank(pct=True, method="average")
            pr = pr if sign > 0 else 1 - pr
            top, bot = sub[pr > 0.8], sub[pr <= 0.2]
            t = nw_t(ic, lags)
            rec.update({f"{part}_ic": ic.mean(), f"{part}_t": t, f"{part}_dates": len(ic),
                        f"{part}_win": (sub["pnl"] > 0).mean() * 100, f"{part}_r": sub["r"].mean(),
                        f"{part}_top_win": (top["pnl"] > 0).mean() * 100, f"{part}_top_r": top["r"].mean(),
                        f"{part}_bot_win": (bot["pnl"] > 0).mean() * 100, f"{part}_bot_r": bot["r"].mean()})
            good &= (t >= (2.0 if part == "disc" else 1.0)
                     and rec[f"{part}_top_win"] > rec[f"{part}_win"] and rec[f"{part}_top_r"] > rec[f"{part}_r"])
        rec["passes"] = bool(good)
        out.append(rec)
    res = pd.DataFrame(out)
    res.attrs["cut"], res.attrs["dates"] = cut, len(dates)
    return res


def pick_view(picks_csv: str, p: dict, f: dict, uni: pd.DataFrame) -> pd.DataFrame:
    """Percentile (0-100, high = the predicted good side) of each factor on the pick date."""
    pk = pd.read_csv(picks_csv)
    if "counted" in pk.columns:
        pk = pk[pk["counted"].astype(str).str.lower().isin(("true", "1", "yes"))]
    idx = {d: i for i, d in enumerate(p["close"].index)}
    rows = []
    for _, r in pk.iterrows():
        d, s = str(r["recommendation_date"])[:10], r["symbol"]
        if d not in idx or s not in p["close"].columns:
            continue
        rec = {"symbol": s, "date": d, "outcome": r["outcome"], "pnl_pct": r["pnl_pct"],
               "r_multiple": r.get("r_multiple"), "label": r.get("quick_pick_label")}
        base = uni.iloc[idx[d]]
        for k, (_, sign, _) in FACTORS.items():
            x = f[k].iloc[idx[d]]
            v, pool = x.get(s), x[base].dropna()
            q = (pool < v).mean() * 100 if v == v and len(pool) >= MIN_NAMES else np.nan
            rec[k] = q if sign > 0 else 100 - q
        rows.append(rec)
    return pd.DataFrame(rows)


def stored_beta_check(db: str, true_beta: pd.Series) -> list[str]:
    """Old "beta" (volatility x 15) and the live one (analysis/market_beta.py) against
    this study's 60-day regression beta, on the last day's universe."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            from analysis.market_beta import compute_beta, load_market_returns
            mkt, src = load_market_returns(conn)
            px = pd.read_sql("SELECT symbol, date, close FROM daily_prices WHERE exchange='NSE' "
                             "AND close > 0 ORDER BY symbol, date", conn)
            px = px[px["symbol"].isin(true_beta.index)]
            old, new = {}, {}
            for s, g in px.groupby("symbol"):
                old[s] = g["close"].pct_change().dropna().tail(90).std() * 15
                new[s] = compute_beta(g["date"], g["close"], mkt)
        finally:
            conn.close()
    except Exception as e:
        return [f"Stored beta not readable: {e}"]
    j = pd.DataFrame({"old": old, "new": pd.Series(new, dtype=float)}).join(true_beta.rename("true")).dropna()
    if len(j) < 3:
        return ["Too few stocks to compare."]
    out = [f"Stocks compared: {len(j)} · market = {src}"]
    for k, name in (("old", "Old figure (volatility x 15)"), ("new", "New beta")):
        rate = 6 + 5.5 * j[k]
        out.append(f"{name}: median {j[k].median():.2f}, below 0.8 for {(j[k] < .8).mean() * 100:.0f} %, "
                   f"DCF rate above its 10 % floor for {(rate > 10).mean() * 100:.0f} %, "
                   f"rank correlation with the 60-day regression beta {j[k].rank().corr(j['true'].rank()):+.2f}")
    return out


def table(df: pd.DataFrame, fmt: dict) -> list[str]:
    lines = ["| " + " | ".join(fmt) + " |", "|" + "---|" * len(fmt)]
    for _, r in df.iterrows():
        cells = []
        for col, spec in fmt.values():
            x = r.get(col)
            cells.append("—" if x is None or (isinstance(x, float) and x != x) else format(x, spec))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def report(p, obs, res, picks, beta_lines) -> str:
    c = p["close"]
    deliv = p["delivery_pct"].notna().sum(axis=1)
    out = ["# Order-flow / volatility factor study", "",
           f"Prices: {c.index[0]} to {c.index[-1]}, {len(c)} trading days, {c.shape[1]} NSE symbols "
           f"({p['n_funds']} ETF / fund / index symbols left out). Days with delivery history: {int((deliv >= 0.5 * c.notna().sum(axis=1)).sum())} of {len(c)}.",
           f"Test: {len(obs):,} simulated trades on {res.attrs['dates']} dates; holdout starts {res.attrs['cut']}.",
           "Rules, factors and the pass rule are fixed in the script's header.", "",
           "Trades on one date share the same market, so the trade count overstates the evidence; "
           "the t-values are computed over dates.", "", "## Baseline (every stock in the universe)", ""]
    won = obs["why"].isin(["TARGET"]).mean() * 100
    out += [f"Win {(obs.pnl > 0).mean() * 100:.1f} % · net R {obs.r.mean():+.3f} · net P&L {obs.pnl.mean():+.2f} % · "
            f"Target {won:.1f} % · stop {(obs.why == 'SL').mean() * 100:.1f} % · time {(obs.why == 'TIME').mean() * 100:.1f} %", "",
            "## Factors", "",
            "IC and t are signed so that positive = worked in the predicted direction. "
            "Top fifth = the predicted good side.", ""]
    for part, title in (("disc", "Discovery"), ("hold", "Holdout")):
        out += [f"### {title}", ""] + table(res, {
            "Factor": ("factor", ""), "Group": ("group", ""), "Dates": (f"{part}_dates", ".0f"), "IC": (f"{part}_ic", "+.3f"), "t": (f"{part}_t", "+.2f"),
            "Win % all": (f"{part}_win", ".1f"), "Win % top": (f"{part}_top_win", ".1f"), "Win % bottom": (f"{part}_bot_win", ".1f"),
            "R all": (f"{part}_r", "+.3f"), "R top": (f"{part}_top_r", "+.3f"), "R bottom": (f"{part}_bot_r", "+.3f")}) + [""]
    ok = res[res.passes].factor.tolist()
    out += [f"**Passes the fixed rule: {', '.join(ok) if ok else 'none'}** ({len(res)} factors tried).", "",
            "## Market state on the entry date (one row per tercile of dates)", ""]
    by = obs.groupby("date").agg(win=("pnl", lambda x: (x > 0).mean() * 100), r=("r", "mean"),
                                 mkt_vol=("mkt_vol", "first"), mkt_trend=("mkt_trend", "first")).dropna()
    for col, name in (("mkt_vol", "20-day market volatility"), ("mkt_trend", "20-day market return")):
        if len(by) >= 9:
            q = pd.qcut(by[col], 3, labels=["low", "middle", "high"], duplicates="drop") if by[col].nunique() > 3 else None
            if q is not None:
                g = by.groupby(q, observed=True).agg(dates=("r", "size"), win=("win", "mean"), r=("r", "mean")).reset_index(names="state")
                out += [f"### {name}", ""] + table(g, {"State": ("state", ""), "Dates": ("dates", "d"), "Win %": ("win", ".1f"), "Net R": ("r", "+.3f")}) + [""]
    out += ["## Beta check", ""] + [f"- {x}" for x in beta_lines] + [""]
    if picks is not None and len(picks):
        cl = picks[picks.outcome != "OPEN"]
        w, lo = cl[cl.pnl_pct > 0], cl[cl.pnl_pct <= 0]
        g = pd.DataFrame([{"factor": k, "won": w[k].mean(), "lost": lo[k].mean(), "gap": w[k].mean() - lo[k].mean()} for k in FACTORS])
        out += [f"## Gold picks: mean percentile on the pick date ({len(w)} won, {len(lo)} lost)", "",
                "100 = the predicted good side. A lead only: the sample is small.", ""]
        out += table(g, {"Factor": ("factor", ""), "Won": ("won", ".0f"), "Lost": ("lost", ".0f"), "Gap": ("gap", "+.0f")}) + [""]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--picks", default="")
    ap.add_argument("--out", default="factor_study")
    a = ap.parse_args(argv)
    if not os.path.exists(a.db):
        print(f"❌ {a.db} not found")
        return 1
    p = load_panel(a.db)
    f, uni, atr, mkt = build_factors(p)
    obs = run(p, f, uni, atr, mkt)
    if obs.empty:
        print("❌ No date has enough stocks with history — nothing to test")
        return 1
    res = score_factors(obs)
    picks = pick_view(a.picks, p, f, uni) if a.picks and os.path.exists(a.picks) else None
    last = f["true_beta_60"].iloc[-1].where(uni.iloc[-1]).dropna()
    text = report(p, obs, res, picks, stored_beta_check(a.db, last))
    with open(a.out + ".md", "w", encoding="utf-8") as fh:
        fh.write(text)
    res.to_csv(a.out + "_factors.csv", index=False)
    if picks is not None:
        picks.round(1).to_csv(a.out + "_picks.csv", index=False)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
