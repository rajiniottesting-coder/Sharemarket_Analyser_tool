#!/usr/bin/env python3
"""Checks a rehearsal: the whole daily pipeline run on a COPY of the live database
without e-mail and LLM keys (workflow "Rehearsal"). Compares the copy before and
after, reads the workbook it produced, and lists every warning in its log.

Usage: python3 backtest/rehearsal_check.py --before a.db --after b.db --log run.txt [--log2 run2.txt] --out rehearsal.md
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from analysis.deep_value_probation import fair_value_too_high, is_on_probation  # noqa: E402
from analysis.performance_window import PERFORMANCE_SINCE  # noqa: E402

LEVELS = ("cmp_at_recommendation", "stop_loss", "original_stop_loss", "t1")


def rows(db: str, sql: str) -> list[dict]:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cur = c.execute(sql)
        return [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]
    except sqlite3.OperationalError as e:
        print(f"{db}: {e}")
        return []
    finally:
        c.close()


def picks(db: str) -> dict:
    return {(r["symbol"], r["recommendation_date"]): r for r in rows(
        db, "SELECT r.symbol, r.recommendation_date, r.cmp_at_recommendation, r.stop_loss, r.original_stop_loss, r.t1, r.track_group, "
            "r.rule_version, r.quick_pick_label, r.mos_pct, o.outcome_type, o.outcome_date, o.outcome_price, o.current_pnl_pct "
            "FROM gold_recommendations r JOIN gold_outcomes o USING (symbol, recommendation_date)")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    for k in ("before", "after", "log", "log2", "out"):
        ap.add_argument(f"--{k}", default="")
    a = ap.parse_args(argv)
    L, bad = ["# Rehearsal of the daily pipeline on a copy of the live database", ""], []

    def check(ok, text):
        L.append(f"- {'✅' if ok else '❌'} {text}")
        if not ok:
            bad.append(text)

    old, new = picks(a.before), picks(a.after)
    log = {r["symbol"]: r for r in rows(a.after, "SELECT * FROM corporate_action_log WHERE status='APPLIED' AND exchange='NSE'")}
    L += ["## Tracked picks", ""]
    check(not set(old) - set(new), f"no pick lost ({len(old)} before, {len(new)} after)")
    moved, restated = [], []
    for k, r in old.items():
        n = new.get(k)
        if n and any(abs((n[c] or 0) - (r[c] or 0)) > 1e-6 for c in LEVELS):
            ratios = [r[c] / n[c] for c in LEVELS if n[c] and r[c]]
            ok = k[0] in log and max(ratios) - min(ratios) < 1e-6
            (restated if ok else moved).append(f"{k[0]} {k[1]} ÷{ratios[0]:.4g}")
    check(not moved, "entry, stop and Target unchanged" + (f" except: {moved}" if moved else "")
          + (f"; restated for a split / bonus: {restated}" if restated else ""))
    ch = [f"{k[0]} {k[1]}: {r['outcome_type']} → {new[k]['outcome_type']} {new[k]['outcome_date']} ({new[k]['current_pnl_pct']:+.1f} %)"
          for k, r in old.items() if k in new and new[k]["outcome_type"] != r["outcome_type"]]
    check(not any(r["outcome_type"] != "OPEN" and k in new and new[k]["outcome_type"] != r["outcome_type"] and k[0] not in log for k, r in old.items()),
          f"no closed result changed. Status changes: {ch or 'none'}")
    drift = [k for k, r in old.items() if k in new and r["outcome_type"] not in ("OPEN",) and k[0] not in log
             and abs((r["current_pnl_pct"] or 0) - (new[k]["current_pnl_pct"] or 0)) > 0.01]
    check(not drift, f"no closed P&L changed {drift or ''}")
    added = {k: r for k, r in new.items() if k not in old}
    L.append(f"- New picks in this run: {[(k[0], r['track_group'], r['quick_pick_label'], r['mos_pct'], r['rule_version']) for k, r in added.items()] or 'none'}")
    check(not any(r["track_group"] == "GOLD" and (is_on_probation(r["quick_pick_label"]) or fair_value_too_high(r["mos_pct"])) for r in added.values()),
          "no new Gold pick with the DEEP VALUE label or above the fair-value limit")

    L += ["", "## Splits, bonuses, NSE reports", ""]
    st = {r["status"]: r["n"] for r in rows(a.after, "SELECT status, COUNT(*) n FROM corporate_action_log WHERE exchange='NSE' GROUP BY status")}
    rd = rows(a.after, "SELECT COUNT(*) n, MIN(day) a, MAX(day) b, SUM(actions) x, SUM(meetings) y FROM nse_report_days")
    L.append(f"- Log: {st}; report days: {rd[0] if rd else '—'}")
    check(bool(rd and rd[0]["n"] and rd[0]["x"] and rd[0]["y"]), "NSE's daily reports were read")
    sb = rows(a.after, "SELECT date, round(open,2) o, round(close,2) c, prev_close FROM daily_prices WHERE symbol='SBCL' AND exchange='NSE' ORDER BY date DESC LIMIT 5")
    L.append(f"- SBCL bars: {sb}")
    ti = rows(a.after, "SELECT rsi_14, atr_14, sma_200 FROM technical_indicators WHERE symbol='SBCL' ORDER BY date DESC LIMIT 1")
    L.append(f"- SBCL indicators: {ti}")

    L += ["", "## Workbook", ""]
    files = sorted(glob.glob("*Full_Dashboard*.xlsx"), key=os.path.getmtime)
    check(bool(files), f"workbook written: {files[-1] if files else '—'}")
    if files:
        import openpyxl
        wb = openpyxl.load_workbook(files[-1], data_only=True)
        L.append(f"- Sheets: {wb.sheetnames}")
        fd = next(wb[n] for n in wb.sheetnames if "Full Dash" in n)
        n_rows = sum(1 for r in range(5, fd.max_row + 1) if fd.cell(r, 1).value)
        check(n_rows >= 95, f"dashboard rows: {n_rows}")
        pf = next(wb[n] for n in wb.sheetnames if "Performance" in n)
        cells = [[str(c.value) for c in row if c.value is not None] for row in pf.iter_rows()]
        flat = {v for r in cells for v in r}
        shown = sorted({k[0] for k in new if k[1] < PERFORMANCE_SINCE} & flat - {k[0] for k in new if k[1] >= PERFORMANCE_SINCE})
        check(not shown, f"no pick from before {PERFORMANCE_SINCE} on the Performance sheet {shown or ''}")
        L += ["- Performance sheet, first lines:"] + [f"  - {' | '.join(r)[:230]}" for r in cells[:14] if r]
        gd = next(wb[n] for n in wb.sheetnames if "Gold" in n)
        L += ["- Gold sheet:"] + [f"  - {' | '.join(str(c.value) for c in row[:9] if c.value is not None)[:330]}" for row in gd.iter_rows(min_row=1, max_row=12) if row[0].value]

    for name in ("log", "log2"):
        f = getattr(a, name)
        if not f or not os.path.exists(f):
            continue
        txt = open(f, encoding="utf-8", errors="replace").read()
        L += ["", f"## Run log {'(second run on the same day)' if name == 'log2' else ''}", ""]
        check("Traceback" not in txt and "UnboundLocalError" not in txt, "no crash in the log")
        check("Execute" in txt or "✅ Gate passed" in txt, "gate passed")
        want = ("Universe:", "✂️", "🗞️", "📦", "🥇", "🧪", "👥", "Market regime", "logged", "Pipeline", "AI cards", "beta:", "CONTINUATION", "Closed this run", "Gate passed")
        L += [f"  - {x.strip()[:260]}" for x in txt.splitlines() if any(w in x for w in want)][:45]
        warn = [x.strip()[:220] for x in txt.splitlines() if re.search(r"⚠|❌|skipped \(|failed|Error", x)]
        L += ["", f"Warnings ({len(warn)}):", ""] + [f"  - {x}" for x in dict.fromkeys(warn)][:60]
    L[2:2] = [f"**{'PASS' if not bad else 'FAIL: ' + '; '.join(b[:90] for b in bad)}**", ""]
    text = "\n".join(L) + "\n"
    print(text)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(text)
    return 1 if bad else 0          # the run on GitHub turns red


if __name__ == "__main__":
    sys.exit(main())
