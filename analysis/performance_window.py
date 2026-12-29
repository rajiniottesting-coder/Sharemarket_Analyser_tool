"""What the Performance sheet counts, and two honest yardsticks (v17.25).

Owner decision 29-Dec-2026: the sheet starts again. It shows only picks made on
or after PERFORMANCE_SINCE, i.e. under the rules of v17.24 and later. Nothing is
deleted: every earlier pick stays in gold_recommendations / gold_outcomes and is
still tracked to its end, and backtest/compare_periods.py (workflow
"Gold_Pick_Replay") sets the two periods side by side.

Returns are also shown after trading costs and next to the Nifty 50 over the
same days. COST_PCT: a delivery round trip costs about 0.22 % in STT, stamp
duty, exchange fees and GST, plus the depository's fixed charge per sale;
slippage is not in it.
"""
from __future__ import annotations

from datetime import date

import pandas as pd

PERFORMANCE_SINCE = "2026-12-29"      # first pick date shown
COST_PCT = 0.25
_CLOSED = {"SL_HIT", "TRAIL_SL", "T1_HIT", "T2_HIT", "T3_HIT", "EXPIRED"}


def since_text() -> str:
    d = date.fromisoformat(PERFORMANCE_SINCE)
    return f"{d.day} {d.strftime('%b %Y')}"


def in_window(rec_date) -> bool:
    return str(rec_date or "")[:10] >= PERFORMANCE_SINCE


def split_window(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(rows shown on the sheet, earlier rows). Rows without the column are shown."""
    if df is None or df.empty or "recommendation_date" not in df.columns:
        return (pd.DataFrame() if df is None else df), pd.DataFrame()
    m = df["recommendation_date"].map(in_window).astype(bool)
    return df[m].copy(), df[~m].copy()


def earlier_line(earlier: pd.DataFrame) -> str:
    if earlier is None or earlier.empty:
        return ""
    n_open = int((earlier["outcome_type"] == "OPEN").sum())
    return (f"{len(earlier)} earlier picks are kept in the database and not shown here"
            + (f"; {n_open} of them {'is' if n_open == 1 else 'are'} still open and still tracked" if n_open else "") + ".")


def nifty_change(returns, start, end) -> float | None:
    """Nifty 50 change in % from the close of `start` to the close of `end`."""
    if returns is None or len(returns) == 0:
        return None
    a, b = str(start or "")[:10], str(end or "")[:10]
    idx = returns.index
    if not a or not b or b < a or idx[0] > a:
        return None
    if (date.fromisoformat(b) - date.fromisoformat(max(idx[0], idx[-1]))).days > 5:
        return None                       # the series ends too early
    r = returns[(idx > a) & (idx <= b)]
    return round(float((1 + r).prod() - 1) * 100, 2)


def yardsticks(rows, returns) -> dict:
    """Averages over closed or open rows of get_outcome_stats: gross, after costs, Nifty."""
    out = {"n": 0, "gross": [], "net": [], "r_net": [], "nifty": [], "vs": []}
    for r in rows:
        try:
            entry = float(r.get("cmp_at_recommendation") or 0)
            closed = str(r.get("outcome_type")) in _CLOSED
            px = float((r.get("outcome_price") if closed else r.get("current_price")) or 0)
            stop = float(r.get("original_stop_loss") or 0) or float(r.get("stop_loss") or 0)
        except (TypeError, ValueError):
            continue
        if not entry > 0 or not px > 0:
            continue
        g = (px / entry - 1) * 100
        out["n"] += 1
        out["gross"].append(g)
        out["net"].append(g - COST_PCT)
        if entry > stop > 0:
            out["r_net"].append((g - COST_PCT) / ((entry - stop) / entry * 100))
        n = nifty_change(returns, r.get("recommendation_date"),
                         r.get("outcome_date") if closed else r.get("last_checked_date"))
        if n is not None:
            out["nifty"].append(n)
            out["vs"].append(g - COST_PCT - n)
    return out
