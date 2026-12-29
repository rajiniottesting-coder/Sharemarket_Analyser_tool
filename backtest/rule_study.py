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
import tempfile
import time
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from backtest.factor_study import MIN_BARS, MIN_NAMES, SPLIT, STEP, build_factors, load_panel, nw_t  # noqa: E402
from database import corporate_actions as ca  # noqa: E402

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
def fetch_results(client, d0: date, d1: date, max_seconds=1500) -> tuple[pd.DataFrame, str]:
    """BSE filings in the category 'Result': (code, moment published)."""
    rows, t0, d, note = [], time.time(), d1, ""
    while d >= d0 and not note:                # newest first: that is where the picks are
        a, page = max(d - timedelta(days=6), d0), 1
        while True:
            if time.time() - t0 > max_seconds:
                note = f"stopped after {max_seconds} s; results known from {a + timedelta(days=7)} on"
                break
            try:
                j = client.announcements(page_no=page, category="Result",
                                         from_date=datetime.combine(a, datetime.min.time()),
                                         to_date=datetime.combine(d, datetime.min.time()))
            except Exception as e:
                note = f"BSE stopped answering at {a} page {page}: {type(e).__name__}: {str(e)[:80]}"
                break
            tab = j.get("Table") or []
            rows += [(str(r.get("SCRIP_CD")), str(r.get("NEWS_DT") or r.get("DT_TM") or "")[:19]) for r in tab]
            total = int(((j.get("Table1") or [{}])[0]).get("ROWCNT") or 0)
            if not tab or page * len(tab) >= total or page > 200:
                break
            page += 1
        d = a - timedelta(days=1)
    df = pd.DataFrame(rows, columns=["code", "at"]).drop_duplicates()
    df["at"] = pd.to_datetime(df["at"], errors="coerce")
    return df.dropna(), note or "complete"


def result_days(df: pd.DataFrame, conn, symbols) -> dict:
    """symbol -> sorted ordinals of the first trading moment after each filing."""
    code_isin = pd.read_sql("SELECT DISTINCT bse_code code, isin FROM daily_prices WHERE bse_code<>'' AND length(isin)=12", conn)
    code_isin["code"] = code_isin["code"].astype(str).str.replace(".0", "", regex=False)
    isin_sym = pd.read_sql("SELECT DISTINCT isin, symbol FROM daily_prices WHERE exchange='NSE' AND length(isin)=12", conn)
    m = code_isin.merge(isin_sym, on="isin")[["code", "symbol"]].drop_duplicates()
    x = df.merge(m, on="code")
    x = x[x["symbol"].isin(set(symbols))]
    # Published after 15:30 = the next day's news.
    day = x["at"].dt.normalize() + pd.to_timedelta((x["at"].dt.hour * 60 + x["at"].dt.minute >= 930).astype(int), unit="D")
    x = x.assign(o=[d.date().toordinal() for d in day])
    return {s: np.unique(g["o"]) for s, g in x.groupby("symbol")}


def due(res, sym, o) -> float:
    """1 = results within RESULT_DAYS after day o, 0 = not, nan = no results known for the stock."""
    r = res.get(sym)
    if r is None:
        return np.nan
    return float(((r > o) & (r <= o + RESULT_DAYS)).any())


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
def check_corporate_actions(conn, client) -> tuple[list[str], pd.DataFrame]:
    out = ca.run_corporate_actions(conn, client)
    rows = pd.DataFrame(out["rows"], columns=["symbol", "exchange", "ex_date", "factor", "source", "detail", "status", "stored_ratio", "bars", "picks"])
    n = rows[(rows.exchange == "NSE")]
    L = ["## Split / bonus adjustment", ""] + [f"- {x.strip()}" for x in out["lines"]]
    L.append(f"- NSE stocks: {(n.status == 'APPLIED').sum()} applied, {(n.status == 'NO_JUMP').sum()} announced but not visible in the stored prices")
    log = conn.execute("SELECT status, COUNT(*) FROM corporate_action_log GROUP BY status").fetchall()
    L.append(f"- Log: {dict(log)}")
    again = ca.run_corporate_actions(conn, client)
    L.append(f"- Second run applies: {again['applied']} (must be 0)")
    ap = n[n.status == "APPLIED"].sort_values("ex_date", ascending=False)
    ap_b = ap[ap.source == "BSE"].head(40)
    agree = known = 0
    odd = []
    for r in ap_b.itertuples():
        y = ca.fetch_yahoo_splits(r.symbol)
        if y is None:
            continue
        near = [v for k, v in y.items() if abs((datetime.strptime(k, "%Y-%m-%d") - datetime.strptime(r.ex_date, "%Y-%m-%d")).days) <= 5]
        known += 1
        if near and abs(np.prod(near) / r.factor - 1) < 0.02:
            agree += 1
        else:
            odd.append(f"{r.symbol} {r.ex_date} BSE ×{r.factor:g} Yahoo {near or 'none'}")
    L.append(f"- Checked against Yahoo: {agree} of {known} the same ratio" + (f"; different: {'; '.join(odd[:10])}" if odd else ""))
    L.append("- SBCL: " + (str(ap[ap.symbol == 'SBCL'][["ex_date", "factor", "stored_ratio", "bars"]].to_dict("records")) or "not found"))
    since = (date.today() - timedelta(days=400)).isoformat()
    left = [x for x in ca.price_falls(conn, since) if x[2] >= 1.4]
    L.append(f"- Falls of 29 % or more between two bars still in the data: {len(left)} — " + ", ".join(f"{s} {d} ÷{q:.2f}" for s, d, q in left[:15]))
    L += ["", "| Stock | Ex-date | Ratio | Stored jump | Source | Detail |", "|---|---|---|---|---|---|"]
    L += [f"| {r.symbol} | {r.ex_date} | {r.factor:g} | {r.stored_ratio:.2f} | {r.source} | {r.detail} |" for r in ap.head(40).itertuples()]
    return L + [""], rows


def fmt(x, s="+.2f"):
    return "—" if x is None or x != x else format(x, s)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--picks", default="replay_results.csv")
    ap.add_argument("--dashboards", default=os.path.join(ROOT, "backtest", "dashboard_rows_2026H2.csv"))
    ap.add_argument("--out", default="rule_study")
    ap.add_argument("--result-seconds", type=int, default=1500)
    a = ap.parse_args(argv)
    try:
        from bse import BSE
        client = BSE(download_folder=tempfile.mkdtemp(prefix="bse_"))
    except Exception as e:
        client = None
        print(f"BSE client: {e}")

    conn = sqlite3.connect(a.db)                   # a throw-away copy on the runner
    lines, act = check_corporate_actions(conn, client)
    act.to_csv(f"{a.out}_actions.csv", index=False)
    print("\n".join(lines))
    out = ["# Rule study", "", "Rules and pass marks are fixed in the script's header.", ""] + lines

    p = load_panel(a.db)
    p["_ord"] = np.array([date.fromisoformat(d).toordinal() for d in p["close"].index])
    _, uni, atr, _ = build_factors(p)
    days = p["close"].index

    res, note = {}, "no BSE client"
    res_from = p["_ord"][-1]
    if client is not None:
        rdf, note = fetch_results(client, date.fromisoformat(days[MIN_BARS - 1]), date.today(), a.result_seconds)
        if len(rdf):
            res = result_days(rdf, conn, p["close"].columns)
            res_from = rdf["at"].min().date().toordinal()
        note = f"{len(rdf):,} filings from {rdf['at'].min() if len(rdf) else '—'}, {len(res)} NSE stocks; {note}"
        try:
            nxt = client.resultCalendar()
            note += f". Upcoming results list: {len(nxt)} entries, e.g. {[(r.get('short_name'), r.get('meeting_date')) for r in nxt[:3]]}"
        except Exception as e:
            note += f". Upcoming results list not available: {type(e).__name__}"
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
