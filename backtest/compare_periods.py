#!/usr/bin/env python3
"""Earlier picks against the picks the Performance sheet shows (v17.25, read-only).

The sheet starts at PERFORMANCE_SINCE (analysis/performance_window.py). This
prints the stored outcomes of both periods side by side, and the DEEP VALUE
forward test whose rule was fixed on 23-Nov-2026 (analysis/deep_value_probation).

Usage: python3 backtest/compare_periods.py [--db market_data.db]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from analysis.deep_value_probation import (PROBATION_MIN_CLOSED, PROBATION_SINCE, change_verdict,  # noqa: E402
                                           forward_verdict, is_on_probation, r_multiple)
from analysis.performance_window import COST_PCT, PERFORMANCE_SINCE, in_window, yardsticks  # noqa: E402

CLOSED = {"SL_HIT", "TRAIL_SL", "T1_HIT", "T2_HIT", "T3_HIT", "EXPIRED"}


def load(db: str) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return pd.read_sql("SELECT r.*, o.outcome_type, o.outcome_date, o.outcome_price, o.current_price, "
                           "o.last_checked_date FROM gold_recommendations r JOIN gold_outcomes o "
                           "USING (symbol, recommendation_date)", conn).to_dict("records")
    finally:
        conn.close()


def _stop(r) -> float:
    for k in ("original_stop_loss", "stop_loss"):
        try:
            if float(r.get(k) or 0) > 0:
                return float(r[k])
        except (TypeError, ValueError):
            pass
    return 0.0


def tally(rows) -> dict:
    rows = list(rows)
    cl = [r for r in rows if r.get("outcome_type") in CLOSED]
    rr = [x for x in (r_multiple(r.get("cmp_at_recommendation"), _stop(r), r.get("outcome_price")) for r in cl) if x is not None]
    y = yardsticks(cl, None)
    return {"picks": len(rows), "closed": len(cl), "won": sum(x > 0 for x in rr), "r": rr, "net": y["net"]}


def groups(rows) -> dict:
    gold = [r for r in rows if r.get("track_group") != "CONTROL"]
    old = [r for r in gold if not in_window(r.get("recommendation_date"))]
    dv = lambda r: is_on_probation(r.get("quick_pick_label"))
    return {f"Before {PERFORMANCE_SINCE}: all Gold picks": tally(old),
            f"Before {PERFORMANCE_SINCE}: without DEEP VALUE": tally(r for r in old if not dv(r)),
            f"Since {PERFORMANCE_SINCE}: Gold picks": tally(r for r in gold if in_window(r.get("recommendation_date"))),
            f"Since {PERFORMANCE_SINCE}: left out (DEEP VALUE or above 40 %)": tally(
                r for r in rows if r.get("track_group") == "CONTROL" and in_window(r.get("recommendation_date")))}


def deep_value_test(rows) -> tuple[dict, dict]:
    w = [r for r in rows if str(r.get("recommendation_date"))[:10] >= PROBATION_SINCE]
    g = {"DEEP VALUE": tally(r for r in w if is_on_probation(r.get("quick_pick_label"))),
         "All other picks": tally(r for r in w if not is_on_probation(r.get("quick_pick_label")))}
    return g, forward_verdict(g["DEEP VALUE"]["r"], g["All other picks"]["r"])


def table(gs: dict) -> list[str]:
    out = ["| Group | Picks | Closed | Won | Win % | Avg R | Total R | Avg P&L after costs |", "|---|---|---|---|---|---|---|---|"]
    for name, s in gs.items():
        n = len(s["r"])
        out.append(f"| {name} | {s['picks']} | {s['closed']} | {s['won']} | "
                   + (f"{s['won'] / n * 100:.1f} | {sum(s['r']) / n:+.2f} | {sum(s['r']):+.1f} | {sum(s['net']) / len(s['net']):+.2f} % |"
                      if n else "— | — | — | — |"))
    return out


def report(rows) -> str:
    g = groups(rows)
    _, without, b, _ = g.values()
    t, v = deep_value_test(rows)
    return "\n".join(["# Earlier picks and picks since the restart", "", *table(g), "",
                      f"Result: {change_verdict(without['r'], b['r'])}. Compare “Gold picks” with “without DEEP VALUE”: "
                      "leaving that group out lifts the win rate over “all Gold picks” by itself. "
                      f"Costs: {COST_PCT:g} % per trade; R is before costs.", "",
                      f"## DEEP VALUE against all other picks, logged from {PROBATION_SINCE}", "", *table(t), "",
                      f"Decision: {v['code']} — {v['text']} (rule fixed 23-Nov-2026, checked after {PROBATION_MIN_CLOSED} closed picks).", ""])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    text = report(load(a.db))
    print(text)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
