"""
reporting/report_formatter.py — the short card per stock in the text report

v17.26: every line reads the field the Excel shows. Until then the card asked for
names that nothing fills (de, f_score, rev_growth, pat_growth, vix, fii_7d …) and
printed "D/E: 0", "F-Score: 0/9" and "VIX: 0" for every stock.
"""
from analysis.figure_check import num

LINE = "-" * 54


def _v(stock, key, unit="", sign=False, digits=2):
    """One figure as text; "—" when it is not known."""
    raw = stock.get(key)
    x = num(raw)
    if x is None:
        return str(raw) if raw not in (None, "") else "—"
    text = f"{round(x, digits):+g}" if sign else f"{round(x, digits):.10g}"
    return text + unit


def _words(value):
    if isinstance(value, (list, tuple, set)):
        value = " · ".join(str(x) for x in value if x)
    return str(value or "").strip()


class ReportFormatter:
    def format_investor_card(self, stock):
        s = stock
        lines = [f"{s.get('symbol', '')} | {_words(s.get('company_name')) or '—'} | {_words(s.get('sector')) or 'General'}",
                 f"[{s.get('verdict', '—')}] [Score {_v(s, 'composite_score', digits=1)}] "
                 f"[{_words(s.get('cap_category')) or '—'}] [{_words(s.get('exchange_tag')) or '—'}]"]
        if (num(s.get("spike_count")) or 0) >= 1:
            lines.append(f"Spike score {_v(s, 'spike_count')}/6: {_words(s.get('spike_triggers')) or '—'}")
        lines += [LINE,
                  f"CMP: ₹{_v(s, 'close')} ({_v(s, 'day_change', '%', True)} today) | "
                  f"52W: ₹{_v(s, 'low_52w')}–₹{_v(s, 'high_52w')} | Vol: {_v(s, 'vol_ratio', 'x')} avg",
                  "Weekly: " + "  ".join(f"{w}W: {_v(s, f'{w}w_chg', '%', True)}" for w in (2, 4, 6, 8)),
                  LINE]
        # No fair-value model could be used (CFV 0): the engine's -100 % is not a finding.
        if (num(s.get("cfv")) or 0) <= 0:
            lines.append("Fair Value (CFV): — (no model available) | MoS: —")
        else:
            mos = num(s.get("mos_pct")) or 0
            lines.append(f"Fair Value (CFV): ₹{_v(s, 'cfv')} | Models range: ₹{_v(s, 'cfv_low')} – ₹{_v(s, 'cfv_high')}")
            lines.append(f"MoS: {_v(s, 'mos_pct')}% [{s.get('mos_label', '—')}] — price is "
                         f"{'below' if mos > 0 else 'above'} fair value")
        lines += [LINE,
                  f"PE: {_v(s, 'pe', 'x')} | PB: {_v(s, 'pb', 'x')} | P/CF: {_v(s, 'p_cf', 'x')} | PEG: {_v(s, 'peg')} | "
                  f"Earn Yld: {_v(s, 'earnings_yield', '%')} | Div Yld: {_v(s, 'div_yield', '%')}",
                  f"ROE: {_v(s, 'roe', '%')} | D/E: {_v(s, 'debt_equity')} | FCF Yld: {_v(s, 'fcf_yield', '%')} | "
                  f"F-Score: {_v(s, 'piotroski_f')}/9",
                  f"Latest quarter ({_words(s.get('q_end')) or '—'}) vs a year before: sales {_v(s, 'rev_yoy', '%', True)}, "
                  f"net profit {_v(s, 'pat_yoy', '%', True)}",
                  LINE,
                  f"Early Entry Score: {_v(s, 'early_entry_score')}/100 | Storm Score: {_v(s, 'storm_score')}/10",
                  f"Stock's own trend stage: {_words(s.get('rotation_stage')) or '—'}"]
        if _words(s.get("smart_money_signals")):
            lines.append(f"Smart Money: {_words(s.get('smart_money_signals'))}")
        if s.get("bs_status") in ("WATCH", "ALERT"):
            lines.append(f"Balance sheet [{s['bs_status']}]: {_words(s.get('bs_output')) or '—'}")
        if str(s.get("data_check", "")).startswith("Left out"):
            lines.append(f"Self-check: {s['data_check']}")
        return "\n".join(lines)
