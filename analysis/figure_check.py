"""
analysis/figure_check.py — v17.26 · units of the stored figures, and a daily
check that a stock's own figures agree with each other

UNITS. backfill_history stores Yahoo's figures in fundamental_metrics in fixed
units; readers convert with the two functions below and never guess from the size
of the number. Until v17.26 master_funnel took "below 2" to mean "a fraction":
a ROE of 1.74 % was shown and scored as 174 %, and a debt of 2 % of equity as a
D/E of 1.97 (193 of 1,704 dashboard rows, Jul-Dec 2026).
  percent        ROE, ROA, gross / EBITDA / net margin, dividend yield, payout
  percent of     de_ratio (Yahoo's debtToEquity: 45.2 = debt is 45.2 % of
  equity         equity); shown as a ratio, 0.452

SELF-CHECK. Several figures can be worked out twice from different Yahoo fields.
When the two results are far apart, at least one is wrong and nothing says which,
so the figure is shown as "—" and not scored. The limits are wide on purpose:
they catch a wrong unit or a wrong period, not a small difference in definition.

Pure Python, no I/O.
"""
from __future__ import annotations

UNKNOWN = "—"
_FINANCIAL = ("financial", "finance", "bank", "nbfc", "insurance")


def num(v):
    """float(v), or None when it is missing or not a number."""
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def percent(v, lo=None, hi=None):
    """A stored percent figure for display: rounded, "—" when missing (0),
    held inside [lo, hi]."""
    x = num(v)
    if not x:
        return UNKNOWN
    if hi is not None:
        x = min(x, hi)
    if lo is not None:
        x = max(x, lo)
    return round(x, 2)


def debt_to_equity(stored_percent, total_debt=None, cash=None):
    """D/E as a ratio, or None when it is not known. Yahoo leaves the field out
    for companies without debt: 0 debt next to a known cash figure is a real 0."""
    x = num(stored_percent)
    if x and x > 0:
        return round(x / 100, 3)
    if (num(total_debt) or 0) == 0 and (num(cash) or 0) > 0:
        return 0.0
    return None


def is_financial(sector) -> bool:
    """Banks, lenders, insurers. Debt is their raw material, so Altman Z,
    Beneish M, interest cover and net debt / EBITDA say nothing about them."""
    s = str(sector or "").lower()
    return any(k in s for k in _FINANCIAL)


def _far(a, b, factor, gap) -> bool:
    lo, hi = sorted((abs(a), abs(b)))
    return abs(a - b) > gap and (a * b <= 0 or hi > factor * lo)


def check_stock(st: dict) -> list:
    """Names of the figures that contradict each other. Each of them is replaced
    by "—", together with the number the score reads."""
    out = []
    ey, pb = num(st.get("earnings_yield")), num(st.get("pb"))

    # ROE = earnings yield x P/B
    roe = num(st.get("roe"))
    if roe is not None and ey and ey > 0 and pb and pb > 0 and _far(roe, ey * pb, 2.0, 5.0):
        out.append("ROE")
        st["roe"], st["roe_num"] = UNKNOWN, 0

    # D/E = total debt / (market cap / P/B)
    de, debt, mcap = num(st.get("debt_equity")), num(st.get("total_debt")), num(st.get("mcap_cr"))
    if de is not None and debt is not None and mcap and mcap > 0 and pb and pb > 0 \
            and _far(de, debt / (mcap / pb), 3.0, 0.15):
        out.append("D/E")
        st["debt_equity"] = UNKNOWN
        st.pop("de_ratio_num", None)

    # dividend yield = payout x earnings yield
    dy, pay = num(st.get("div_yield")), num(st.get("payout_ratio"))
    if dy is not None and pay and pay > 0 and ey and ey > 0 and _far(dy, pay * ey / 100, 1.5, 1.0):
        out.append("Div Yield")
        st["div_yield"] = UNKNOWN

    # one shareholder group cannot be counted twice
    pro, fii = num(st.get("promoter_pct")), num(st.get("fii_pct"))
    if pro is not None and fii is not None and pro + fii > 100.5:
        out.append("FII %")
        st["fii_pct"] = st["public_float"] = UNKNOWN

    # today's close belongs inside its own 52-week range
    c, hi, lo = num(st.get("close")), num(st.get("high_52w")), num(st.get("low_52w"))
    if c and hi and lo and not (lo * 0.98 <= c <= hi * 1.02):
        out.append("52W range")
        st["high_52w"] = st["low_52w"] = UNKNOWN
    return out


def check_all(stocks) -> dict:
    """Run check_stock on every stock and store the result in st["data_check"].
    Returns {"stocks": n, "ok": n, "flags": {symbol: [names]}}."""
    flags = {}
    for st in stocks:
        try:
            bad = check_stock(st)
        except Exception:                       # a check never stops a run
            bad = ["not checked"]
        st["data_check"] = "OK" if not bad else "Left out: " + ", ".join(bad)
        if bad:
            flags[str(st.get("symbol", "?"))] = bad
    n = len(stocks)
    return {"stocks": n, "ok": n - len(flags), "flags": flags}
