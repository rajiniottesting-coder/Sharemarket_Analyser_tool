#!/usr/bin/env python3
"""Four trading rules on past prices, before any of them goes live (read-only).

FIXED BEFORE THE FIRST RUN (29-Dec-2026), so the result is a test, not a search:

  Prices    split / bonus adjusted first (database/corporate_actions), on a copy.
  Baseline  buy at the next day's open; stop = 3 x ATR %, 4.5-15 %; Target =
            1.5 x stop; the live trailing steps; at most 21 bars; 0.25 % cost.
  E1 confirmation   buy only when the price passes the pick day's high within 3
                    bars (at the high, or at the open when it opens above it).
  E2 break-even     once the price has been one stop distance above entry, the
                    stop moves to entry from the next bar on.
  E3 results        no new pick when quarterly results come out within the next
                    7 calendar days (after the pick day's close).
                    First run (52473538281): no dates, BSE did not answer. Second run:
                    board meetings from NSE's daily file, as announced by the pick day.
  E4 fair value     no pick with a margin of safety above 40 %.

  Universe test     E1-E3: every liquid NSE company, every 5th trading day (the
                    factor study's universe). E4: the stocks on 21 past dashboards
                    with a margin of safety above 15 %.
  Gold-pick test    all counted picks, with their own stop, Target and horizon.

  PASS needs ALL of:
    universe, first 60 % of dates  t >= 2.0 (E4, few dates: 1.0)
    universe, last 40 %            t >= 1.0 (E4: same sign)
    win % higher in both parts     (not for E2: a break-even exit is no win)
    Gold picks                     average R higher (and win % higher, not for E2)
  t = mean per-date difference in net R, Newey-West.

Usage: python3 backtest/rule_study.py --db market_data.db --picks replay_results.csv
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from backtest.factor_study import MIN_BARS, MIN_NAMES, SPLIT, STEP, build_factors, load_panel, nw_t  # noqa: E402
from database import corporate_actions as ca  # noqa: E402
from ingestion.nse_daily_reports import refresh  # noqa: E402

COST, SL_MULT, SL_MIN, SL_MAX, RR, HOLD = 0.25, 3.0, 4.5, 15.0, 1.5, 21
CONFIRM_BARS, RESULT_DAYS, MOS_MIN, MOS_CAP = 3, 7, 15.0, 40.0
BAD_JUMP = 0.45        # after the adjustment: a demerger or a broken bar
HORIZON = {"SHORT TERM": 30, "POSITIONAL": 90, "LONG TERM": 270}


# ── one trade ─────────────────────────────────────────────────────────────────
def trade(O, H, L, C, D, t, sl, tgt, *, confirm=False, breakeven=False, bars=HOLD, days=None):
    """Enter after bar t; sl / tgt in %. -> (net P&L %, R, how it ended) or None.
    Ends: SL, TRAIL, TARGET, TIME, OPEN (data ran out), NOFILL. D = day ordinals."""
    n = len(C)
    if t + 1 >= n:
        return None
    if confirm:
        trig, e, b0 = H[t], None, None
        for b in range(t + 1, min(t + 1 + CONFIRM_BARS, n)):
            if O[b] >= trig or H[b] > trig:
                e, b0 = max(O[b], trig), b
                break
        if e is None:
            return (0.0, 0.0, "NOFILL") if t + CONFIRM_BARS < n else None
    else:
        e, b0 = O[t + 1], t + 1
    if not e > 0:
        return None
    stop0, target, trail, peak = e * (1 - sl / 100), e * (1 + tgt / 100), 0.0, e
    px, why = C[min(n, b0 + bars) - 1], "TIME"
    b = b0
    while True:
        if b >= n:
            px, why = C[n - 1], "OPEN"
            break
        if (b - b0 >= bars) if days is None else (D[b] - D[t] > days):
            px, why = C[b - 1], "TIME"
            break
        stop = max(stop0, trail)
        first = confirm and b == b0            # filled inside this bar, maybe after its low
        if L[b] <= stop:
            px, why = (stop if first else min(O[b], stop)), ("TRAIL" if trail > stop0 else "SL")
            break
        if H[b] >= target:
            px, why = max(target, e if first else O[b]), "TARGET"
            break
        peak = max(peak, H[b])
        gain = (peak / e - 1) * 100
        lock = 1.12 if gain >= 25 else 1.09 if gain >= 20 else 1.05 if gain >= 15 else (
            1.0 if gain >= 12 and D[b] - D[t] >= 10 else 0.0)
        if breakeven and gain >= sl:
            lock = max(lock, 1.0)
        trail = max(trail, e * lock)
        b += 1
    pnl = (px / e - 1) * 100 - COST
    return pnl, pnl / sl, why


def series(p, sym):
    """Bars of one stock without the days it did not trade."""
    c = p["close"][sym].to_numpy()
    ok = np.flatnonzero(~np.isnan(c))
    o, h, l = (p[k][sym].to_numpy()[ok] for k in ("open", "high", "low"))
    c = c[ok]
    o = np.where(np.isnan(o), c, o)
    h = np.where(np.isnan(h), np.maximum(o, c), h)
    l = np.where(np.isnan(l), np.minimum(o, c), l)
    return o, h, l, c, p["_ord"][ok], {int(i): k for k, i in enumerate(ok)}


# ── quarterly results ─────────────────────────────────────────────────────────
def result_days(conn) -> dict:
    """symbol -> [(ordinal of the board meeting on results, ordinal of the day NSE announced it)]."""
    out = {}
    for s, d, seen in conn.execute("SELECT symbol, meeting_date, first_seen FROM nse_board_meetings WHERE results=1"):
        out.setdefault(s, []).append((date.fromisoformat(d).toordinal(), date.fromisoformat(seen).toordinal()))
    return out


def due(res, sym, o) -> float:
    """1 = on day o NSE had announced results for one of the next RESULT_DAYS days."""
    r = res.get(sym)
    if r is None:
        return np.nan
    return float(any(o < m <= o + RESULT_DAYS and seen <= o for m, seen in r))


# ── universe ──────────────────────────────────────────────────────────────────
def universe_run(p, atr, uni, res, res_from) -> pd.DataFrame:
    A, U, cols, idx = atr.to_numpy(), uni.to_numpy(), list(p["close"].columns), p["close"].index
    S, rows = {}, []
    c = p["close"]
    jump = (c.ffill() / c.ffill().shift(1) - 1).abs().to_numpy() > BAD_JUMP
    for t in range(MIN_BARS - 1, len(idx) - HOLD - CONFIRM_BARS, STEP):
        js = np.flatnonzero(U[t])
        if len(js) < MIN_NAMES:
            continue
        for j in js:
            if jump[t + 1:t + 1 + HOLD + CONFIRM_BARS, j].any():
                continue
            s = cols[j]
            if s not in S:
                S[s] = series(p, s)
            o, h, l, cl, d, pos = S[s]
            k, sl = pos[t], float(np.clip(A[t, j] * SL_MULT, SL_MIN, SL_MAX))
            base = trade(o, h, l, cl, d, k, sl, RR * sl)
            e1 = trade(o, h, l, cl, d, k, sl, RR * sl, confirm=True)
            e2 = trade(o, h, l, cl, d, k, sl, RR * sl, breakeven=True)
            if not base or not e1 or not e2:
                continue
            day = int(p["_ord"][t])
            rows.append((idx[t], t, s, *base, *e1, e2[0], e2[1], e2[2], due(res, s, day) if day >= res_from else np.nan))
    return pd.DataFrame(rows, columns=["date", "t", "symbol", "pnl", "r", "why", "pnl1", "r1", "why1", "pnl2", "r2", "why2", "due"])


def per_date(obs, rule):
    """date -> (difference in R, win % with, win % without, R with, R without, trades kept)."""
    out = []
    for (d, t), g in obs.groupby(["date", "t"]):
        if rule == "E1":
            k = g[g.why1 != "NOFILL"]
            a, b, w = k.r1, g.r, (k.pnl1 > 0)
        elif rule == "E2":
            a, b, w = g.r2, g.r, (g.pnl2 > 0)
        elif rule == "E3":
            g = g[g.due.notna()]
            k = g[g.due == 0]
            if (g.due == 1).sum() < 10 or len(k) < 10:
                continue
            a, b, w = k.r, g.r, (k.pnl > 0)
        else:                                             # E4 on dashboards
            k = g[g.mos_pct <= MOS_CAP]
            if len(k) < 5 or len(g) - len(k) < 5:
                continue
            a, b, w = k.r, g.r, (k.pnl > 0)
        out.append((d, t, a.mean() - b.mean(), w.mean() * 100, (g.pnl > 0).mean() * 100, a.mean(), b.mean(), len(a), len(g)))
    return pd.DataFrame(out, columns=["date", "t", "diff", "win_with", "win_without", "r_with", "r_without", "kept", "all"])


def judge(pd_: pd.DataFrame, rule: str, all_dates) -> dict:
    e4 = rule == "E4"
    ds = sorted(all_dates)
    cut = ds[int(len(ds) * SPLIT)] if len(ds) > 4 else (ds[-1] if ds else "")
    cut_t = pd_.loc[pd_.date >= cut, "t"].min() if len(pd_) else 0
    out, ok = {"rule": rule, "cut": cut}, len(pd_) > 0
    for part, x in (("first", pd_[pd_.t + HOLD < cut_t] if not e4 else pd_[pd_.date < cut]), ("last", pd_[pd_.date >= cut])):
        tv = nw_t(x["diff"], 4) if len(x) else float("nan")
        out[part] = dict(dates=len(x), t=tv, **{c: x[c].mean() for c in ("diff", "win_with", "win_without", "r_with", "r_without")},
                         kept=x["kept"].sum() / max(1, x["all"].sum()) * 100)
        need = (1.0 if e4 else 2.0) if part == "first" else (0.0 if e4 else 1.0)
        ok &= bool(len(x) >= 4 and tv >= need and out[part]["diff"] > 0)
        if rule != "E2":
            ok &= bool(out[part]["win_with"] > out[part]["win_without"])
    out["universe_ok"] = bool(ok)
    return out


# ── past dashboards (E4) and Gold picks ───────────────────────────────────────
def dashboard_run(path, p, atr) -> pd.DataFrame:
    x = pd.read_csv(path)
    idx = {d: i for i, d in enumerate(p["close"].index)}
    rows, checked, off = [], 0, 0
    for r in x.itertuples():
        t = idx.get(r.date)
        if t is None or r.symbol not in p["close"].columns or t + 1 + HOLD > len(idx):
            continue
        o, h, l, c, d, pos = series(p, r.symbol)
        a = atr[r.symbol].iloc[t]
        if t not in pos or not a > 0:
            continue
        checked += 1
        off += abs(c[pos[t]] / r.close - 1) > 0.03     # date check (or a later split)
        sl = float(np.clip(a * SL_MULT, SL_MIN, SL_MAX))
        z = trade(o, h, l, c, d, pos[t], sl, RR * sl)
        if z:
            rows.append((r.date, t, r.symbol, *z, r.mos_pct, r.verdict, r.label, r.score))
    out = pd.DataFrame(rows, columns=["date", "t", "symbol", "pnl", "r", "why", "mos_pct", "verdict", "label", "score"])
    out.attrs["note"] = f"{checked} rows matched to stored prices, {off} with another close"
    return out


def picks_run(path, p, res, res_from) -> pd.DataFrame:
    x = pd.read_csv(path)
    if "counted" in x.columns:
        x = x[x["counted"].astype(str).str.lower().isin(("true", "1"))]
    idx = {d: i for i, d in enumerate(p["close"].index)}
    rows = []
    for r in x.to_dict("records"):
        t, s = idx.get(str(r["recommendation_date"])[:10]), r["symbol"]
        if t is None or s not in p["close"].columns:
            continue
        o, h, l, c, d, pos = series(p, s)
        e, sl, tg = (float(r.get(k) or 0) for k in ("cmp_at_recommendation", "stop_loss", "t1"))
        if t not in pos or not e > sl > 0 or not tg > e:
            continue
        a = dict(sl=(e - sl) / e * 100, tgt=(tg - e) / e * 100, days=HORIZON.get(str(r.get("time_horizon")).upper(), 90))
        z = [trade(o, h, l, c, d, pos[t], **a, **kw) for kw in ({}, {"confirm": True}, {"breakeven": True})]
        if None in z:
            continue
        day = int(p["_ord"][t])
        rows.append(dict(symbol=s, date=str(r["recommendation_date"])[:10], label=r.get("quick_pick_label"), mos_pct=r.get("mos_pct"),
                         live=r.get("outcome"), live_pnl=r.get("pnl_pct"),
                         pnl=z[0][0], r=z[0][1], why=z[0][2], pnl1=z[1][0], r1=z[1][1], why1=z[1][2],
                         pnl2=z[2][0], r2=z[2][1], why2=z[2][2], due=due(res, s, day) if day >= res_from else np.nan))
    return pd.DataFrame(rows)


def pick_rule(k: pd.DataFrame, rule: str) -> dict:
    """Closed picks: (n, win %, avg R) with and without the rule."""
    m = lambda x, pn, r: (len(x), (x[pn] > 0).mean() * 100 if len(x) else np.nan, x[r].mean() if len(x) else np.nan)
    if not len(k):
        return {"without": (0, np.nan, np.nan), "with": (0, np.nan, np.nan), "ok": False}
    b = k[k.why != "OPEN"]
    if rule == "E1":
        w = m(k[~k.why1.isin(["OPEN", "NOFILL"])], "pnl1", "r1")
    elif rule == "E2":
        q = k[(k.why != "OPEN") & (k.why2 != "OPEN")]
        b, w = q, m(q, "pnl2", "r2")
    elif rule == "E3":
        b = b[b.due.notna()]
        w = m(b[b.due == 0], "pnl", "r")
    else:
        b = b[pd.to_numeric(b.mos_pct, errors="coerce").notna()]
        w = m(b[pd.to_numeric(b.mos_pct) <= MOS_CAP], "pnl", "r")
    b = m(b, "pnl", "r")
    return {"without": b, "with": w, "ok": bool(w[0] >= 5 and w[2] > b[2] and (rule == "E2" or w[1] > b[1]))}


# ── split / bonus check ───────────────────────────────────────────────────────
# Ratios looked up in the press, not in the code's own sources.
KNOWN = {("SBCL", "2026-12-24"): 3.0, ("BOSCHLTD", "2026-12-23"): 20.0, ("CHOICEIN", "2026-12-18"): 2.0, ("KAPSTON", "2026-12-10"): 5.0,
         ("SPAL", "2026-12-10"): 5.0, ("TECHM", "2026-11-30"): 2.0, ("INTERARCH", "2026-11-30"): 5.0, ("RNBDENIMS", "2026-04-02"): 3.0,
         ("KAPSTON", "2026-03-06"): 1.5, ("AJMERA", "2026-01-14"): 5.0, ("AJMERA", "2026-01-15"): None, ("ORIENTTECH", "2026-01-05"): 1.1}


def check_corporate_actions(conn) -> tuple[list[str], pd.DataFrame]:
    since = (date.today() - timedelta(days=400)).isoformat()
    before = {(s, d) for s, d, q in ca.price_falls(conn, since, 1.4)}
    nr = refresh(conn, max_seconds=1500)
    out = ca.run_corporate_actions(conn)
    rows = pd.DataFrame(out["rows"], columns=["symbol", "exchange", "ex_date", "factor", "detail", "status", "stored_ratio", "bars", "picks",
                                              "gap", "confirmed", "bar", "before"])
    n = rows[rows.exchange == "NSE"]
    ap = n[n.status == "APPLIED"].sort_values("ex_date", ascending=False)
    # From the log, not from this run: the daily pipeline has applied most of them already.
    got = {(s, d): f for s, d, f in conn.execute("SELECT symbol, ex_date, factor FROM corporate_action_log "
                                                 "WHERE exchange='NSE' AND status='APPLIED'")}
    bad = {k: got.get(k) for k, v in KNOWN.items() if abs((got.get(k) or 0) - (v or 0)) > 0.01}
    again = ca.run_corporate_actions(conn)
    left = [x for x in ca.price_falls(conn, since, 1.4)]
    named = [f"{s_} {d}" for s_, d, _ in left if any(k[0] == s_ and abs(ca._days(k[1], d)) <= 3 for k in ca.announced(conn))]
    ok = not bad and not named and again["applied"] == 0 and nr["left"] == 0
    L = ["## Split / bonus adjustment", "", f"**{'PASS' if ok else 'FAIL'}**", "",
         f"- NSE report bundles: {nr['read']} days read, {nr['left']} not read, {nr['seconds']} s"
         + (f"; no answer for {nr['failed'][:5]}" if nr["failed"] else "")]
    L += [f"- {x.strip()}" for x in out["lines"]]
    L.append(f"- NSE stocks: {len(ap)} applied, {(n.status == 'NO_JUMP').sum()} announced but not visible in the stored prices: "
             + ", ".join(f"{r.symbol} {r.ex_date} ×{r.factor:g} (prices {r.stored_ratio:.2f}{', not in the last file' if not r.confirmed else ''})" for r in n[n.status == "NO_JUMP"].head(25).itertuples()))
    L.append(f"- Known cases {len(KNOWN) - len(bad)} of {len(KNOWN)} right" + (f"; wrong or missing: {bad}" if bad else ""))
    L.append(f"- Second run applies: {again['applied']} (must be 0)")
    L.append(f"- Overnight falls of 29 % or more: {len(before)} before, {len(left)} after"
             + (f"; NSE names a reason for {named}" if named else ""))
    for s_, d, q in left[:12]:
        bars = conn.execute("SELECT date, open, close, prev_close FROM daily_prices WHERE symbol=? AND exchange='NSE' AND date<=? "
                            "ORDER BY date DESC LIMIT 2", (s_, d)).fetchall()[::-1]
        L.append(f"  - {s_} ÷{q:.2f}: {bars}")
    pc = conn.execute("SELECT l.symbol, l.factor, p.prev_close, (SELECT close FROM daily_prices q WHERE q.symbol=l.symbol AND q.exchange='NSE' "
                      "AND q.date<l.ex_date ORDER BY date DESC LIMIT 1) FROM corporate_action_log l JOIN daily_prices p ON p.symbol=l.symbol "
                      "AND p.exchange='NSE' AND p.date=l.ex_date WHERE l.status='APPLIED' AND l.exchange='NSE'").fetchall()
    L.append(f"- Ex-date bars whose previous close now equals the adjusted close: {sum(abs(a / b - 1) < .02 for *_, a, b in pc if a and b)} of {len(pc)}")
    jumps = []
    for r in ap.itertuples():
        if ca.parse_factor(r.detail) and not r.gap and not ca.parse_rights(r.detail):
            jumps.append(r.stored_ratio / r.factor - 1)
    if jumps:
        L.append(f"- Opening move left after the adjustment: median {np.median(np.abs(jumps)) * 100:.1f} %, largest {np.max(np.abs(jumps)) * 100:.1f} %")
    # Does Yahoo's earnings figure follow a split? P/E before the ex-date against P/E after it.
    pe = []
    for r in ap.itertuples():
        a_, b_ = (conn.execute(f"SELECT date, pe_ttm, pb FROM fundamental_metrics WHERE symbol=? AND pe_ttm>0 AND date {o} ORDER BY date {w} LIMIT 1",
                               (r.symbol, r.bar)).fetchone() for o, w in (("< ?", "DESC"), (">= ?", "")))
        if a_ and b_ and r.factor >= 1.5 and ca._days(a_[0], b_[0]) <= 60:
            pe.append(f"{r.symbol} ×{r.factor:.3g}: P/E {a_[1]:.1f} ({a_[0]}) → {b_[1]:.1f} ({b_[0]}), P/B {a_[2]:.1f} → {b_[2]:.1f}")
    L.append(f"- Yahoo's P/E before and after the ex-date (must not fall by the ratio): " + ("; ".join(pe[:20]) or "no stock with both"))
    odd = ap[ap.gap.astype(bool) | ap.detail.map(lambda x: bool(ca.parse_rights(x)))]
    L += [f"- {r.symbol} {r.ex_date} ×{r.factor:.3g} (prices {r.stored_ratio:.2f}, bars {r.before} → {r.bar}): {r.detail}" for r in odd.head(30).itertuples()]
    L += ["", "| Stock | Ex-date | Ratio | Stored jump | NSE's wording |", "|---|---|---|---|---|"]
    L += [f"| {r.symbol} | {r.ex_date} | {r.factor:.4g} | {r.stored_ratio:.2f} | {r.detail} |" for r in ap.head(80).itertuples()]
    return L + [""], rows


def fmt(x, s="+.2f"):
    return "—" if x is None or x != x else format(x, s)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--picks", default="replay_results.csv")
    ap.add_argument("--dashboards", default=os.path.join(ROOT, "backtest", "dashboard_rows_2026H2.csv"))
    ap.add_argument("--out", default="rule_study")
    a = ap.parse_args(argv)
    conn = sqlite3.connect(a.db)                   # a throw-away copy on the runner
    lines, act = check_corporate_actions(conn)
    act.to_csv(f"{a.out}_actions.csv", index=False)
    print("\n".join(lines))
    out = ["# Rule study", "", "Rules and pass marks are fixed in the script's header.", ""] + lines

    p = load_panel(a.db)
    p["_ord"] = np.array([date.fromisoformat(d).toordinal() for d in p["close"].index])
    _, uni, atr, _ = build_factors(p)
    days = p["close"].index

    res = result_days(conn)
    first = conn.execute("SELECT MIN(day) FROM nse_report_days").fetchone()[0] or days[-1]
    res_from = date.fromisoformat(first).toordinal() + 10
    note = f"{sum(map(len, res.values())):,} results meetings of {len(res):,} NSE stocks, announced from {first} on"
    print("Results:", note)

    obs = universe_run(p, atr, uni, res, res_from)
    dash = dashboard_run(a.dashboards, p, atr) if os.path.exists(a.dashboards) else pd.DataFrame()
    picks = picks_run(a.picks, p, res, res_from) if os.path.exists(a.picks) else pd.DataFrame()
    obs.to_csv(f"{a.out}_universe.csv.gz", index=False)
    dash.to_csv(f"{a.out}_dashboards.csv", index=False)
    picks.to_csv(f"{a.out}_picks.csv", index=False)

    out += ["## Data", "", f"- Prices {days[0]} to {days[-1]}, {len(days)} trading days",
            f"- Results dates: {note}", f"- Universe: {len(obs):,} trades on {obs.date.nunique()} dates; baseline win "
            f"{(obs.pnl > 0).mean() * 100:.1f} %, net R {obs.r.mean():+.3f}",
            f"- E1 filled {(obs.why1 != 'NOFILL').mean() * 100:.0f} % of the signals; results due within {RESULT_DAYS} days: {fmt(obs.due.mean() * 100, '.0f')} %",
            f"- Dashboards: {dash.attrs.get('note', '—')}", f"- Gold picks: {len(picks)}", "", "## Verdict", "",
            "| Rule | Result | Universe | Gold picks |", "|---|---|---|---|"]
    detail, names = [], {"E1": "E1 confirmation", "E2": "E2 break-even", "E3": "E3 results", "E4": "E4 fair value"}
    nd = picks[picks.label != "DEEP VALUE"] if len(picks) else picks
    for rule in names:
        src = dash[dash.mos_pct > MOS_MIN] if rule == "E4" and len(dash) else dash if rule == "E4" else obs
        pdx = per_date(src, rule) if len(src) else per_date(obs.head(0), "E2")
        j = judge(pdx, rule, pdx.date.unique() if rule in ("E3", "E4") else obs.date.unique())
        k, kn = pick_rule(picks, rule), pick_rule(nd, rule)
        out.append(f"| {names[rule]} | **{'PASS' if j['universe_ok'] and k['ok'] else 'FAIL'}** | {'ok' if j['universe_ok'] else 'no'} | {'ok' if k['ok'] else 'no'} |")
        detail += [f"### {names[rule]}", "", "| Universe | Dates | Kept % | Win % without | with | R without | with | Difference | t |", "|---|---|---|---|---|---|---|---|---|"]
        for part in ("first", "last"):
            x = j[part]
            detail.append(f"| {part} part | {x['dates']} | {fmt(x['kept'], '.0f')} | {fmt(x['win_without'], '.1f')} | {fmt(x['win_with'], '.1f')} | "
                          f"{fmt(x['r_without'], '+.3f')} | {fmt(x['r_with'], '+.3f')} | {fmt(x['diff'], '+.3f')} | {fmt(x['t'])} |")
        detail += ["", "| Gold picks (closed) | n without | Win % | avg R | n with | Win % | avg R |", "|---|---|---|---|---|---|---|"]
        for nm, q in (("all", k), ("not DEEP VALUE", kn)):
            detail.append(f"| {nm} | {q['without'][0]} | {fmt(q['without'][1], '.1f')} | {fmt(q['without'][2])} | {q['with'][0]} | {fmt(q['with'][1], '.1f')} | {fmt(q['with'][2])} |")
        if rule == "E3" and len(obs):
            for nm, x in (("results due", obs[obs.due == 1]), ("not due", obs[obs.due == 0])):
                detail.append(f"- {nm}: {len(x):,} trades, {(x.pnl > 0).mean() * 100:.1f} % won, {x.r.mean():+.3f} R" if len(x) else f"- {nm}: none")
        detail.append("")
    if len(dash):
        g = dash.assign(mos=pd.cut(dash.mos_pct, [-1000, -30, 0, 15, 40, 100, 1000]))
        for title, by in (("margin of safety", "mos"), ("verdict", "verdict"), ("Quick Pick label", "label")):
            q = g.groupby(by, observed=True).agg(n=("r", "size"), win=("pnl", lambda x: (x > 0).mean() * 100), r=("r", "mean"))
            detail += [f"### Past dashboards by {title} (all stocks shown, information only)", "", f"| {title} | n | Win % | net R |", "|---|---|---|---|"]
            detail += [f"| {i} | {v.n:.0f} | {v.win:.1f} | {v.r:+.3f} |" for i, v in q.iterrows()] + [""]
    if len(picks):
        c = picks[(picks.why != "OPEN") & picks.live.isin(["T1_HIT", "SL_HIT", "TRAIL_SL", "EXPIRED"])]
        detail += ["### Check of the simulator", "", f"Closed Gold picks: correlation of this baseline's P&L with the live tracker's "
                   f"{c.pnl.corr(pd.to_numeric(c.live_pnl)):.2f} on {len(c)} picks (entry is the next open here, the pick day's close there).", ""]
    text = "\n".join(out + [""] + detail)
    with open(f"{a.out}.md", "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    conn.close()
    return 1 if "**FAIL**" in lines else 0      # split check only: a rule may fail, that is a result


if __name__ == "__main__":
    sys.exit(main())
