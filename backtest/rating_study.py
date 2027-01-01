#!/usr/bin/env python3
"""Do the rating's points and three Gold conditions say anything about what follows?
Read-only, on past prices. (v17.26)

FIXED BEFORE THE FIRST RUN (30-Dec-2026), so the result is a test, not a search:

  Trade      the baseline of backtest/rule_study.py: buy at the next open, stop
             3 x ATR % (4.5-15 %), Target 1.5 x stop, live trailing, 21 bars, 0.25 % cost.
  Universe   every liquid NSE company, every 5th trading day, prices adjusted for
             splits; only what was known at that day's close.

  A  Technical points      master_funnel's own lines (30-33 % of the rating)
  B  Early Entry points    master_funnel's own lines, the part made of price, volume
                           and delivery (15-17 % of the rating); no fair value, no holdings
  C  3-day price move >= 0    Gold condition 14
  D  Storm Score >= 5         Gold condition 4, on 20 past dashboards: points from the
                              corrected figures, beta from the prices before each day;
                              without holdings changes, which were not known then
  E  RSI <= 70                Gold condition 4 (added 1-Jan-2027, before its first run).
                              Why: on 20 past dashboards the 118 stocks above 70 did better
                              (+0.06 R) than the others (-0.27 R). That is where the idea is
                              from, so it is no proof; the universe decides, with the same marks.

  A, B: mean over the dates of (average R of the third with most points - of the third
        with fewest).  C, D, E: (average R of the stocks that meet it - of the others).
  Tried on 24 sets of random prices first: a rank correlation with R came out at -0.05
  on pure chance (stopped trades are all near -1 R, and the order among them follows
  the width of the stop), so it is not used.

  HELPS      first 60 % of the dates t >= 2.0 and last 40 % t >= 1.0  (D: 1.0 / > 0)
  HURTS      the same with the opposite sign
  NO EVIDENCE   everything else

  What follows from it, also fixed now:
  HELPS → stays.  HURTS → leaves the rating / the Gold conditions, under a new
  GOLD_RULE_VERSION.  NO EVIDENCE → stays as it is.

  NOT testable: the fundamental points. The database keeps only today's fundamentals;
  scoring the past with them would use figures nobody had. From v17.26 every rating
  is stored (table rating_history), so this can be tested later.

Usage: python3 backtest/rating_study.py --db market_data.db --out rating_study
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import textwrap
from datetime import date

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from analysis.market_beta import compute_beta, nifty_returns  # noqa: E402
_argv, sys.argv = sys.argv, sys.argv[:1]                      # backfill_history reads argv at import
from backfill_history import compute_technicals  # noqa: E402
sys.argv = _argv
from backtest.factor_study import MIN_BARS, MIN_NAMES, SPLIT, STEP, build_factors, load_panel, nw_t  # noqa: E402
from backtest.rule_study import BAD_JUMP, HOLD, RR, SL_MAX, SL_MIN, SL_MULT, series, trade  # noqa: E402

STORM_MIN = 5


def live_block(start: str, stop: str) -> str:
    """The pipeline's own lines between two markers, so the study cannot drift from them."""
    with open(os.path.join(ROOT, "master_funnel.py"), encoding="utf-8") as f:
        src = f.read()
    if src.count(start) != 1:
        raise RuntimeError(f"master_funnel.py changed: marker found {src.count(start)} times: {start}")
    i = src.index(start)
    return textwrap.dedent(src[src.rindex("\n", 0, i) + 1:src.index(stop, i)].rstrip(" "))


TECH = compile(live_block("_ts = 50.0  # base", "# ── Pre-compute fundamental_score"), "technical", "exec")
EARLY = compile(live_block("_ede   = EarlyDetectionEngine()", "_escore = min(100, _escore)"), "early", "exec")


def _sf(v, default=0):
    try:
        x = float(v)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def points(st: dict) -> tuple[float, float]:
    from analysis.early_detection_engine import EarlyDetectionEngine
    ns = {"stock": st, "_sf": _sf, "EarlyDetectionEngine": EarlyDetectionEngine}
    exec(TECH, ns)
    exec(EARLY, ns)
    return st["technical_score"], min(100, ns["_escore"])


def stock_at(o, h, l, c, v, dl, k: int, dual: bool) -> dict:
    """The stock as the pipeline saw it after bar k: price, volume, delivery only."""
    a = max(0, k - 274)                                      # 400 calendar days
    hist = pd.DataFrame({"date": np.arange(k + 1 - a), "open": o[a:k + 1], "high": h[a:k + 1],
                         "low": l[a:k + 1], "close": c[a:k + 1], "volume": v[a:k + 1]})
    t = compute_technicals(hist)
    chg = lambda n: (c[k] / c[k - n] - 1) * 100 if k >= n else 0
    avg = np.nanmean(v[max(0, k - 49):k + 1])
    return {"close": c[k], "rsi": t.get("rsi_14"), "adx": t.get("adx"), "macd_signal": t.get("macd_signal_txt"),
            "supertrend": t.get("supertrend"), "above_vwap": t.get("above_vwap"), "obv_signal": t.get("obv_signal"),
            "stoch_k": t.get("stoch_k"), "mfi": t.get("mfi_14"), "sma_200": t.get("sma_200"),
            "vol_ratio": v[k] / avg if avg > 0 else 1.0, "2w_chg": chg(10), "4w_chg": chg(20), "3d_roc": chg(3),
            "delivery_pct": 0 if np.isnan(dl[k]) else dl[k], "high_52w": np.nanmax(h[max(0, k - 251):k + 1]),
            "exchange_tag": "DUAL_LISTED" if dual else "NSE_ONLY"}


class Prices:
    def __init__(self, p):
        self.p, self.S = p, {}
        c = p["close"].ffill()
        self.jump = (c / c.shift(1) - 1).abs().to_numpy() > BAD_JUMP
        self.col = {s: j for j, s in enumerate(p["close"].columns)}

    def get(self, s):
        if s not in self.S:
            o, h, l, c, d, pos = series(self.p, s)
            ok = np.flatnonzero(~np.isnan(self.p["close"][s].to_numpy()))
            self.S[s] = (o, h, l, c, d, pos, np.nan_to_num(self.p["volume"][s].to_numpy()[ok]),
                         self.p["delivery_pct"][s].to_numpy()[ok])
        return self.S[s]

    def result(self, s, t, atr):
        """(net R, P&L %) of the baseline trade, or None."""
        if self.jump[t + 1:t + 1 + HOLD, self.col[s]].any():
            return None
        o, h, l, c, d, pos, *_ = self.get(s)
        if t not in pos or not atr > 0:
            return None
        sl = float(np.clip(atr * SL_MULT, SL_MIN, SL_MAX))
        z = trade(o, h, l, c, d, pos[t], sl, RR * sl)
        return (z[1], z[0]) if z else None


def universe(px: Prices, atr, uni, dual: set, step=STEP) -> pd.DataFrame:
    A, U, idx = atr.to_numpy(), uni.to_numpy(), px.p["close"].index
    cols, rows = list(px.col), []
    for t in range(MIN_BARS - 1, len(idx) - HOLD, step):
        js = np.flatnonzero(U[t])
        if len(js) < MIN_NAMES:
            continue
        for j in js:
            z = px.result(cols[j], t, A[t, j])
            if z is None:
                continue
            o, h, l, c, d, pos, v, dl = px.get(cols[j])
            st = stock_at(o, h, l, c, v, dl, pos[t], cols[j] in dual)
            tech, early = points(st)
            rows.append((idx[t], t, cols[j], z[0], z[1], tech, early, st["3d_roc"], st["rsi"]))
    return pd.DataFrame(rows, columns=["date", "t", "symbol", "r", "pnl", "technical", "early", "move3", "rsi"])


def storm_rows(px: Prices, atr, path, market) -> pd.DataFrame:
    x = pd.read_csv(path)
    at, rows = {d: i for i, d in enumerate(px.p["close"].index)}, []
    for r in x.itertuples():
        t = at.get(r.date)
        if t is None or r.symbol not in px.col or t + 1 + HOLD > len(at):
            continue
        z = px.result(r.symbol, t, atr[r.symbol].iloc[t])
        if z is None:
            continue
        c = px.p["close"][r.symbol].iloc[:t + 1].dropna()
        beta = compute_beta(c.index, c.to_numpy(), market[market.index <= r.date] if market is not None else None)
        rows.append((r.date, t, r.symbol, z[0], z[1], r.points_without_beta + (2 if beta is not None and beta < 0.8 else 0),
                     r.storm_shown, beta))
    return pd.DataFrame(rows, columns=["date", "t", "symbol", "r", "pnl", "storm", "storm_shown", "beta"])


def per_date(obs, col, limit=None) -> pd.DataFrame:
    """One difference in average R per date: at or above the limit against below it,
    or without a limit the top against the bottom third."""
    out = []
    for (d, t), g in obs.groupby(["date", "t"]):
        lo, hi = (limit, limit) if limit is not None else g[col].quantile([1 / 3, 2 / 3])
        up, down = g.r[g[col] >= hi], g.r[g[col] < lo if limit is not None else g[col] <= lo]
        if len(up) >= 5 and len(down) >= 5 and (limit is not None or hi > lo):
            out.append((d, t, up.mean() - down.mean()))
    return pd.DataFrame(out, columns=["date", "t", "x"])


def verdict(pdx: pd.DataFrame, few: bool = False) -> dict:
    """Marks from the header. The first part ends before the last one's trades begin."""
    ds = sorted(pdx.date)
    if len(ds) < 8:
        return {"verdict": "NO EVIDENCE", "why": f"only {len(ds)} dates", "parts": []}
    cut = ds[int(len(ds) * SPLIT)]
    cut_t = pdx.loc[pdx.date >= cut, "t"].min()
    first = pdx[pdx.date < cut] if few else pdx[pdx.t + HOLD < cut_t]
    parts = [(len(x), x.x.mean(), nw_t(x.x, 4)) for x in (first, pdx[pdx.date >= cut])]
    (_, _, t1), (_, m2, t2) = parts
    need1 = 1.0 if few else 2.0
    ok = lambda s: s * t1 >= need1 and (s * m2 > 0 if few else s * t2 >= 1.0)
    return {"verdict": "HELPS" if ok(1) else "HURTS" if ok(-1) else "NO EVIDENCE", "why": "", "parts": parts}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--storm", default=os.path.join(ROOT, "backtest", "dashboard_storm_2026H2.csv"))
    ap.add_argument("--out", default="rating_study")
    ap.add_argument("--market", default="nifty", help="nifty, or 'own' = average of the universe (offline)")
    a = ap.parse_args(argv)
    conn = sqlite3.connect(a.db)
    dual = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM daily_prices WHERE exchange='BSE'")}
    adjusted = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='corporate_action_log'").fetchone()[0]
    conn.close()
    p = load_panel(a.db)
    p["_ord"] = np.array([date.fromisoformat(d).toordinal() for d in p["close"].index])
    _, uni, atr, own = build_factors(p)
    px, days = Prices(p), p["close"].index
    obs = universe(px, atr, uni, dual)
    market = nifty_returns() if a.market == "nifty" else own.dropna()
    st = storm_rows(px, atr, a.storm, market)
    obs.to_csv(f"{a.out}_universe.csv.gz", index=False)
    st.to_csv(f"{a.out}_storm.csv", index=False)

    tests = [("A  Technical points", per_date(obs, "technical"), False, "R"),
             ("B  Early Entry points (price part)", per_date(obs, "early"), False, "R"),
             ("C  3-day price move ≥ 0", per_date(obs, "move3", 0), False, "R"),
             ("E  RSI ≤ 70", per_date(obs.assign(calm=-obs.rsi)[obs.rsi.notna()], "calm", -70), False, "R"),
             ("D  Storm Score ≥ 5", per_date(st, "storm", STORM_MIN), True, "R")]
    f = lambda x, s: "—" if x != x else format(x, s)
    out = ["# Rating study", "", "Rules, pass marks and consequences are fixed in the script's header.", "",
           f"- Prices {days[0]} to {days[-1]}, {len(days)} trading days; split adjustment {'present' if adjusted else 'MISSING'}",
           f"- Universe: {len(obs):,} trades on {obs.date.nunique()} dates, {(obs.pnl > 0).mean() * 100:.1f} % won, {obs.r.mean():+.3f} R",
           f"- Dashboards: {len(st):,} rows on {st.date.nunique()} dates, beta known for {st.beta.notna().mean() * 100:.0f} %", "",
           "| Test | Verdict | First part (dates) | mean | t | Last part (dates) | mean | t |", "|---|---|---|---|---|---|---|---|"]
    for name, x, few, unit in tests:
        v = verdict(x, few)
        cells = " | ".join(f"{n} | {f(m, '+.3f')} {unit} | {f(t, '+.2f')}" for n, m, t in v["parts"]) or f"{v['why']} |  |  |  |  | "
        out.append(f"| {name} | **{v['verdict']}** | {cells} |")
    out += ["", "## Results by group (information only)", ""]
    groups = [("Technical points", obs, pd.cut(obs.technical, [-1, 40, 50, 60, 70, 80, 100])),
              ("Early Entry points", obs, pd.cut(obs.early, [-1, 0, 10, 20, 35, 50, 100])),
              ("3-day price move, %", obs, pd.cut(obs.move3, [-100, -5, -2, 0, 2, 5, 1000], right=False)),
              ("RSI", obs, pd.cut(obs.rsi, [-1, 30, 50, 60, 70, 80, 101])),
              ("RSI, only stocks with 70 or more technical points", obs[obs.technical >= 70], pd.cut(obs[obs.technical >= 70].rsi, [-1, 50, 60, 70, 80, 101])),
              ("Storm Score, corrected", st, st.storm)]
    for title, src, by in groups:
        q = src.groupby(by, observed=True).agg(n=("r", "size"), win=("pnl", lambda y: (y > 0).mean() * 100), r=("r", "mean"))
        out += [f"| {title} | n | Won % | net R |", "|---|---|---|---|"] + [f"| {i} | {g.n:.0f} | {g.win:.1f} | {g.r:+.3f} |" for i, g in q.iterrows()] + [""]
    text = "\n".join(out)
    with open(f"{a.out}.md", "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
