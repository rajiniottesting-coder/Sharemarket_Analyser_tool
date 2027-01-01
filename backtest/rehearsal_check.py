#!/usr/bin/env python3
"""Checks a rehearsal: the whole daily pipeline run on a COPY of the live database
without e-mail and LLM keys (workflow "Rehearsal"). Compares the copy before and
after, reads the workbook it produced, and lists every warning in its log.

Usage: python3 backtest/rehearsal_check.py --before a.db --after b.db --log run.txt [--log2 run2.txt --xlsx1 first.xlsx] --out rehearsal.md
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
from database.corporate_actions import parse_factor  # noqa: E402
from screening.priority_ranker import ANALYSE_N  # noqa: E402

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


def figures(wb, fd, a, check) -> list[str]:
    """v17.26: the corrected figures, the self-check and the rating history."""
    head = {str(c.value or "").replace(" ⓘ", "").strip(): c.column for c in fd[4]}
    st = {fd.cell(r, 1).value: {h: fd.cell(r, c).value for h, c in head.items()} for r in range(5, fd.max_row + 1) if fd.cell(r, 1).value}
    raw = {r["symbol"]: r for r in rows(a.after, "SELECT f.* FROM fundamental_metrics f JOIN (SELECT symbol, MAX(date) d FROM "
                                        "fundamental_metrics GROUP BY symbol) m ON m.symbol=f.symbol AND m.d=f.date")}
    L = ["", "## Figures", ""]
    num = lambda v: v if isinstance(v, (int, float)) else None
    wrong = [f"{s}: {h} {x[h]} against {want:.4g}" for s, x in st.items() if s in raw
             for h, want in (("D/E Ratio", (raw[s].get("de_ratio") or 0) / 100), ("ROE %", raw[s].get("roe") or 0), ("NPM %", raw[s].get("net_margin") or 0))
             if num(x.get(h)) and want and abs(want) < 100 and abs(x[h] - want) > max(0.02, 0.02 * abs(want))]
    check(not wrong, f"D/E, ROE and NPM shown in the unit they are stored in {wrong[:6] or ''}")
    q = {}
    for x in st.values():
        q[x.get("Results Up To")] = q.get(x.get("Results Up To"), 0) + 1
    L.append(f"- Results up to: {dict(sorted(q.items(), key=lambda k: -k[1])[:6])}")
    for h in ("Results Up To", "Rev CAGR 1Y %"):       # the first rehearsals with 300 stocks lacked them from the 151st on
        gap = [s for s, x in st.items() if x.get(h) in (None, "—", "")]
        check(len(gap) <= 0.05 * len(st), f"{h} known for {len(st) - len(gap)} of {len(st)} stocks; not for {gap[:12]}")
    out = {s: x["Data Check"] for s, x in st.items() if x.get("Data Check") != "OK"}
    L.append(f"- Self-check: {len(st) - len(out)} of {len(st)} OK; others: {out}")
    with open(a.log or a.log2, encoding="utf-8", errors="replace") as f:     # the second run comes as --log2
        made = dict(re.findall(r"(ROE|D/E|Div Yield|FII %|52W range) (\d+)", next((x.split("compared:")[1] for x in f if "compared:" in x), "")))
    check(len(made) == 5 and all(int(n) >= 0.2 * len(st) for n in made.values()), f"the self-check had something to compare: {made}")
    wide = [(num(x["FV High (₹)"]) - num(x["FV Low (₹)"])) / x["CFV (₹)"] for x in st.values()
            if num(x["FV High (₹)"]) and num(x["FV Low (₹)"]) and num(x["CFV (₹)"])]
    check(len({round(w, 2) for w in wide}) > 10, f"the fair-value range differs from stock to stock (width {min(wide, default=0):.0%} to {max(wide, default=0):.0%})")
    show = ("Verdict", "Score /100", "D/E Ratio", "ROE %", "Div Yield %", "Altman Z", "Promoter %", "Latest Qtr Rev (₹Cr)", "Rev YoY %", "PAT YoY %",
            "CFV (₹)", "FV Low (₹)", "FV High (₹)", "Data Check")
    L += ["", "| Stock | " + " | ".join(show) + " |", "|---" * (len(show) + 1) + "|"]
    L += [f"| {s} | " + " | ".join(str(x.get(h)) for h in show) + " |" for s, x in list(st.items())[::12]]
    was = {r["symbol"]: r for r in rows(a.before, "SELECT symbol, composite_score, verdict, date FROM latest_analysis_results")}
    both = [(s, was[s]["composite_score"], x["Score /100"], was[s]["verdict"], str(x["Verdict"]).split(" ●")[0].split(" ○")[0])
            for s, x in st.items() if s in was and num(x.get("Score /100")) is not None and was[s]["composite_score"] is not None]
    if both:
        d = sorted(both, key=lambda b: -abs(b[2] - b[1]))
        L += ["", f"- Score before and now, {len(both)} stocks: average {sum(b[1] for b in both) / len(both):.1f} → {sum(b[2] for b in both) / len(both):.1f}; "
              f"BUY {sum(b[3] == 'BUY' for b in both)} → {sum(b[4] == 'BUY' for b in both)}", f"- Largest changes: {d[:15]}"]
    h = rows(a.after, "SELECT made_with, COUNT(*) n, COUNT(DISTINCT date) days, MAX(date) last FROM rating_history GROUP BY made_with")
    L.append(f"- Rating history: {h}")
    check(len(h) >= 2 and any(r["n"] >= 95 for r in h), "past and today's ratings are stored")
    rc = next((wb[n] for n in wb.sheetnames if "Rating Check" in n), None)
    check(rc is not None, "sheet Rating Check written")
    if rc is not None:
        L += [f"  - {' | '.join(str(c.value) for c in r if c.value is not None)[:200]}" for r in rc.iter_rows(max_row=14) if r[0].value]
    al = next(wb[n] for n in wb.sheetnames if "Alert" in n)
    # v17.26.1
    TI = ("RSI (14)", "ADX", "Stoch %K", "MFI", "Support 1 (₹)", "Resist 1 (₹)", "SMA 200")
    zero = [f"{s} {h}" for s, x in st.items() for h in TI if h not in ("Stoch %K", "MFI") and x.get(h) == 0]
    check(not zero, f"no technical figure is a 0 that means not known {zero[:6] or ''}")
    blank = [s for s, x in st.items() if x.get("RSI (14)") == "—"]
    check(len(blank) <= 0.1 * len(st), f"technical figures known for {len(st) - len(blank)} of {len(st)} stocks; not for {blank}")
    gs = wb[next(n for n in wb.sheetnames if "Gold" in n)]
    gold = {str(gs.cell(r, 1).value) for r in range(6, gs.max_row + 1)} & set(st)
    entry = {str(al.cell(r, 3).value) for r in range(3, al.max_row + 1) if al.cell(r, 9).value == "CONSIDER ENTRY"}
    check(entry <= gold, f"CONSIDER ENTRY only for Gold picks (Gold {sorted(gold)}, entry {sorted(entry)})")
    # Splits and bonuses of the last 400 days, by the price factor in the log: the P/B on the
    # sheet against market cap x D/E / debt, which does not depend on the number of shares.
    # Not demergers (VEDL): there the book value itself changes, and Yahoo's totals lag.
    splits = {r["symbol"]: r["factor"] for r in rows(a.after, "SELECT symbol, factor, detail FROM corporate_action_log WHERE exchange='NSE' "
                                                     "AND status='APPLIED' AND factor>=1.4 AND ex_date>=date('now', '-400 days')")
              if parse_factor(r["detail"]) and "DEMERGER" not in r["detail"]}
    cap = {r["symbol"]: float(m[1]) for r in rows(a.after, "SELECT symbol, updated_on u FROM symbol_master")
           if (m := re.search(r"mcap=([0-9.]+)", str(r["u"])))}
    L += ["", "| After a split / bonus | Factor | P/B at Yahoo | P/B shown | From the totals | MoS % |", "|---|---|---|---|---|---|"]
    off, ncmp = [], 0
    for s in sorted(set(splits) & set(st)):
        x, r = st[s], raw.get(s, {})
        de, debt, pb = (r.get("de_ratio") or 0) / 100, r.get("total_debt_cr") or 0, num(x.get("P/B"))
        want = cap[s] * de / debt if cap.get(s) and de > 0.01 and debt > 0 else None
        L.append(f"| {s} | {splits[s]:g} | {r.get('pb')} | {x.get('P/B')} | {want and round(want, 2)} | {x.get('MoS %')} |")
        if want and pb:
            ncmp += 1
            if not 0.5 < pb / want < 2:
                off.append(f"{s} {pb} against {want:.2f}")
    check(not off, f"P/B after a split agrees with the company's totals ({ncmp} of {len(set(splits) & set(st))} compared) {off or ''}")
    with open(a.log or a.log2, encoding="utf-8", errors="replace") as f:
        fixed = [x.strip() for x in f if "🔧" in x]
    L += [f"- P/B or P/E put right or left out: {len(fixed)}"] + [f"  - {x}" for x in fixed]
    check(len(fixed) <= 0.1 * len(st), f"P/B and P/E touched on {len(fixed)} stocks only")
    L += ["- Alert Log, first lines:"] + [f"  - {' | '.join(str(c.value) for c in r[2:9])[:200]}" for r in al.iter_rows(min_row=3, max_row=12) if r[0].value]
    return L


def dashboard(path: str) -> dict:
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    fd = next(wb[n] for n in wb.sheetnames if "Full Dash" in n)
    head = [str(c.value or "").replace(" ⓘ", "").strip() for c in fd[4]]
    return {r[0]: dict(zip(head, r)) for r in fd.iter_rows(min_row=5, values_only=True) if r[0]}


def one_day(st, a, check) -> list[str]:
    """v17.26.2: ratios at the day's close, and two runs for one day that agree."""
    L = ["", "## One trading day, one rating", ""]
    with open(a.log or a.log2, encoding="utf-8", errors="replace") as f:
        L += [f"- {x.strip()}" for x in f if "Market regime:" in x]
    num = lambda v: v if isinstance(v, (int, float)) else None
    raw = {r["symbol"]: r for r in rows(a.after, "SELECT f.symbol, f.date, f.pb, f.ps FROM fundamental_metrics f JOIN (SELECT symbol, MAX(date) d "
                                        "FROM fundamental_metrics GROUP BY symbol) m ON m.symbol=f.symbol AND m.d=f.date")}
    note = {r["symbol"]: (r["u"][:10], float(m[1])) for r in rows(a.after, "SELECT symbol, updated_on u FROM symbol_master")
            if (m := re.search(r"px=([0-9.]+)", str(r["u"]))) and float(m[1]) > 0}
    with open(a.log or a.log2, encoding="utf-8", errors="replace") as f:
        touched = set(re.findall(r"🔧 ([^:]+):", f.read()))
    off, ks = [], {}
    for s, x in st.items():
        c, r = num(x.get("CMP (₹)")), raw.get(s)
        if not c or not r or s not in note or note[s][0] != r["date"] or s in touched:
            continue
        ks[s] = k = c / note[s][1]
        off += [f"{s} {h} {x[h]} against {r[f] * k:.4g}" for h, f in (("P/B", "pb"), ("P/S", "ps"))
                if num(x.get(h)) and r[f] and abs(r[f]) < 499 and abs(x[h] - r[f] * k) > 0.002 * abs(r[f] * k) + 0.0002]
    far = sorted(ks.items(), key=lambda z: -abs(z[1] - 1))
    L.append(f"- Yahoo's price at the fetch noted for {len(ks)} stocks, more than 1 % away from the close: {sum(abs(k - 1) > .01 for k in ks.values())}; "
             f"farthest: {[(s, round(k, 4)) for s, k in far[:8]]}")
    check(len(ks) >= 0.1 * len(st), f"the price is stored with the figures ({len(ks)} of {len(st)} stocks)")
    check(not off, f"P/B and P/S stand at the close of the day {off[:6] or ''}")
    hits = lambda p: {r["symbol"]: (r["streak_hits"], r["streak_window"]) for r in rows(p, "SELECT symbol, streak_hits, streak_window FROM gold_resilience_watch")}
    days = [r["date"] for r in rows(a.after, "SELECT date FROM bearish_days ORDER BY date")]
    now = hits(a.after)
    L.append(f"- Bearish days stored: {days}; streaks: {now}")
    check(all(h <= w <= 5 and w <= len(days) for h, w in now.values()), "no streak is longer than the bearish days")
    if a.xlsx1:
        check(hits(a.before) == now, "a second run adds nothing to the streaks")
        one = dashboard(a.xlsx1)
        cols = [h for h in next(iter(st.values())) if h]
        ch = [(s, h, one[s].get(h), x.get(h)) for s, x in st.items() if s in one for h in cols if one[s].get(h) != x.get(h)]
        big = [c for c in ch if c[1] in ("Verdict", "Verdict /", "Score /100") or (num(c[2]) and num(c[3]) and abs(c[3] / c[2] - 1) > 0.01)]
        L += [f"- Cells that differ between the two runs: {len(ch)} on {len({c[0] for c in ch})} stocks; more than 1 %, or score / verdict: {len(big)}"]
        L += [f"  - {c}" for c in big[:25]]
        check(set(one) == set(st), f"the same stocks {sorted(set(one) ^ set(st))[:6] or ''}")
        moved = [c for c in ch if c[1] == "Verdict" and str(c[2]).split(" ●")[0].split(" ○")[0] != str(c[3]).split(" ●")[0].split(" ○")[0]]
        check(not moved, f"no rating differs between the two runs {moved or ''}")
    return L


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    for k in ("before", "after", "log", "log2", "xlsx1", "out"):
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
        check(n_rows >= 0.95 * ANALYSE_N, f"dashboard rows: {n_rows} of {ANALYSE_N}")
        pf = next(wb[n] for n in wb.sheetnames if "Performance" in n)
        cells = [[str(c.value) for c in row if c.value is not None] for row in pf.iter_rows()]
        flat = {v for r in cells for v in r}
        shown = sorted({k[0] for k in new if k[1] < PERFORMANCE_SINCE} & flat - {k[0] for k in new if k[1] >= PERFORMANCE_SINCE})
        check(not shown, f"no pick from before {PERFORMANCE_SINCE} on the Performance sheet {shown or ''}")
        L += ["- Performance sheet, first lines:"] + [f"  - {' | '.join(r)[:230]}" for r in cells[:14] if r]
        gd = next(wb[n] for n in wb.sheetnames if "Gold" in n)
        L += ["- Gold sheet:"] + [f"  - {' | '.join(str(c.value) for c in row[:9] if c.value is not None)[:330]}" for row in gd.iter_rows(min_row=1, max_row=12) if row[0].value]

        L += figures(wb, fd, a, check)
        L += one_day(dashboard(files[-1]), a, check)

    for name in ("log", "log2"):
        f = getattr(a, name)
        if not f or not os.path.exists(f):
            continue
        txt = open(f, encoding="utf-8", errors="replace").read()
        L += ["", f"## Run log {'(second run on the same day)' if name == 'log2' else ''}", ""]
        check("Traceback" not in txt and "UnboundLocalError" not in txt, "no crash in the log")
        check("Execute" in txt or "✅ Gate passed" in txt, "gate passed")
        want = ("Universe:", "✂️", "🗞️", "📦", "🥇", "🧪", "👥", "Market regime", "logged", "Pipeline", "AI cards", "beta:", "CONTINUATION", "Closed this run", "Gate passed", "🔎", "🔍", "News scope", "Cap mix")
        L += [f"  - {x.strip()[:260]}" for x in txt.splitlines() if any(w in x for w in want)][:60]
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
