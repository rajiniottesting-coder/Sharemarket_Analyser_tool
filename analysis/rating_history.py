"""
analysis/rating_history.py — v17.26 · what happened to earlier ratings

Every stock's rating (verdict, score) is stored once per trading day. From that:
  results()   how the ratings did: the price HORIZON trading days later, next to
              all rated stocks of the same day and to the Nifty 50
  followup()  yesterday's BUY stocks that are no longer a BUY today or have left
              the 100 analysed stocks (14 of 17 on 29-Dec-2026, without a word)

latest_analysis_results keeps only the newest rating per stock, so the history
starts with the 21 dashboards of Jul-Dec 2026 (backtest/dashboard_rows_2026H2.csv).
Those were made with the wrong units corrected in v17.26 and are shown apart.
Prices come from daily_prices (NSE), which is restated for splits; the close
stored with a rating is not used for a return.
"""
from __future__ import annotations

import csv
import os

import pandas as pd

HORIZON = 20                       # trading days, about one month
MIN_SHOWN = 30                     # fewer ratings than this say nothing yet
CORRECT_SINCE = "v17.26"
_OLD = "before " + CORRECT_SINCE
_CSV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "backtest", "dashboard_rows_2026H2.csv")
ORDER = ["BUY", "OVERVALUED", "WATCHLIST", "NEUTRAL", "AVOID"]


def ensure_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS rating_history (
        date TEXT NOT NULL, symbol TEXT NOT NULL, verdict TEXT, score REAL,
        label TEXT, mos_pct REAL, close REAL, made_with TEXT,
        PRIMARY KEY (date, symbol))""")


def seed(conn, path: str = _CSV) -> int:
    """Load the past dashboards once. Returns the rows added."""
    ensure_table(conn)
    if conn.execute("SELECT 1 FROM rating_history WHERE made_with=? LIMIT 1", (_OLD,)).fetchone():
        return 0
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8", newline="") as f:
        rows = [(r["date"], r["symbol"], r["verdict"], _n(r["score"]), r["label"],
                 _n(r["mos_pct"]), _n(r["close"]), _OLD) for r in csv.DictReader(f)]
    cur = conn.executemany("INSERT OR IGNORE INTO rating_history VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return cur.rowcount


def _n(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def record(conn, stocks, run_date: str, made_with: str) -> int:
    """Store today's ratings; a second run on the same day replaces them."""
    ensure_table(conn)
    rows = [(run_date, str(s.get("symbol")), str(s.get("verdict") or ""), _n(s.get("composite_score")),
             str(s.get("label") or ""), _n(s.get("mos_pct")), _n(s.get("close")), made_with)
            for s in stocks if s.get("symbol")]
    conn.execute("DELETE FROM rating_history WHERE date=?", (run_date,))
    conn.executemany("INSERT INTO rating_history VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return len(rows)


def _closes(conn, symbols, since) -> dict:
    out, syms = {}, sorted(set(symbols))
    for i in range(0, len(syms), 400):
        part = syms[i:i + 400]
        for s, d, c in conn.execute(
                f"SELECT symbol, date, close FROM daily_prices WHERE exchange='NSE' AND close>0 "
                f"AND date>=? AND symbol IN ({','.join('?' * len(part))}) ORDER BY symbol, date",
                [since] + part):
            out.setdefault(s, []).append((d, c))
    return out


def measure(conn, nifty=None, horizon: int = HORIZON) -> pd.DataFrame:
    """One row per rating whose `horizon` trading days are over: change in %,
    difference to the average of all ratings of that day, Nifty over the days."""
    from analysis.performance_window import nifty_change
    ensure_table(conn)
    h = pd.read_sql("SELECT date, symbol, verdict, score, mos_pct, made_with FROM rating_history", conn)
    if h.empty:
        return h
    px = _closes(conn, h["symbol"], h["date"].min())
    chg, end = [], []
    for d, s in zip(h["date"], h["symbol"]):
        bars = px.get(s) or []
        i = next((k for k, b in enumerate(bars) if b[0] == d), None)
        ok = i is not None and i + horizon < len(bars)
        chg.append((bars[i + horizon][1] / bars[i][1] - 1) * 100 if ok else None)
        end.append(bars[i + horizon][0] if ok else None)
    h["change"], h["end"] = chg, end
    h = h.dropna(subset=["change"]).copy()
    if h.empty:
        return h
    h["change"] = h["change"].astype(float)
    h["vs_all"] = h["change"] - h.groupby("date")["change"].transform("mean")
    h["nifty"] = [nifty_change(nifty, a, b) for a, b in zip(h["date"], h["end"])]
    return h


def results(conn, nifty=None, horizon: int = HORIZON) -> dict:
    """{"horizon", "periods": [{"name", "days", "from", "to", "rows": [...]}]};
    a row = verdict, n, rose %, average change, against all rated, against Nifty."""
    m = measure(conn, nifty, horizon)
    out = {"horizon": horizon, "periods": []}
    if m.empty:
        return out
    for name, part in ((f"Since {CORRECT_SINCE} (corrected figures)", m[m["made_with"] != _OLD]),
                       (f"Before {CORRECT_SINCE}", m[m["made_with"] == _OLD])):
        if part.empty:
            continue
        rows = []
        for v in ORDER + ["ALL"]:
            g = part if v == "ALL" else part[part["verdict"] == v]
            if g.empty:
                continue
            nf = pd.to_numeric(g["nifty"], errors="coerce").dropna()
            rows.append({"verdict": v, "n": len(g), "rose": float((g["change"] > 0).mean() * 100),
                         "avg": float(g["change"].mean()), "vs_all": float(g["vs_all"].mean()),
                         "vs_nifty": float((g.loc[nf.index, "change"] - nf).mean()) if len(nf) else None})
        out["periods"].append({"name": name, "days": int(part["date"].nunique()),
                               "from": part["date"].min(), "to": part["date"].max(), "rows": rows})
    return out


def one_line(res: dict) -> str:
    """The line on the Full Dashboard: BUY next to all rated stocks."""
    for p in (res or {}).get("periods", []):
        r = {x["verdict"]: x for x in p["rows"]}
        if "BUY" in r and r["BUY"]["n"] >= MIN_SHOWN:
            b, a = r["BUY"], r["ALL"]
            return (f"How BUY ratings did ({p['name'].lower()}): {b['rose']:.0f} % were higher after "
                    f"{res['horizon']} trading days, all rated stocks {a['rose']:.0f} % — see 🔍 Rating Check")
    return ""


def followup(conn, stocks, run_date: str) -> list:
    """Yesterday's BUY stocks that are not a BUY today. `stocks` = today's list."""
    ensure_table(conn)
    prev = conn.execute("SELECT MAX(date) FROM rating_history WHERE date<?", (run_date,)).fetchone()[0]
    if not prev:
        return []
    today = {str(s.get("symbol")): s for s in stocks}
    out = []
    for sym, score in conn.execute(
            "SELECT symbol, score FROM rating_history WHERE date=? AND verdict='BUY' ORDER BY score DESC", (prev,)):
        now = today.get(sym)
        if now is not None and str(now.get("verdict")) == "BUY":
            continue
        px = dict(conn.execute("SELECT date, close FROM daily_prices WHERE exchange='NSE' AND symbol=? "
                               "AND date IN (?,?)", (sym, prev, run_date)).fetchall())
        a, b = px.get(prev), px.get(run_date)
        out.append({"symbol": sym, "date": prev, "score": score, "price_then": a, "price_now": b,
                    "change": round((b / a - 1) * 100, 1) if a and b else None,
                    "verdict_now": str(now.get("verdict")) if now is not None else None,
                    "score_now": _n(now.get("composite_score")) if now is not None else None,
                    "exchange": (now or {}).get("exchange_tag", "—")})
    return out
