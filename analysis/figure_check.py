"""
analysis/figure_check.py — v17.26.2 · units of the stored figures, and a daily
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

import math

UNKNOWN = "—"
NOT_COMPARED = "Nothing to compare"
COMPARISONS = ("ROE", "D/E", "Div Yield", "FII %", "52W range")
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


def dividend_yield(price, paid, forward, payout=None, eps=None, fallback=0.0) -> float:
    """Dividend yield in percent from Rs per share / price; 0 when nothing is known.

    Yahoo has two figures for the year's dividend and either can be wrong: `paid`
    (last 12 months) misses payments (ITC 2.7 % instead of 4.9 on 29-Dec-2026),
    `forward` is the last payment x frequency (Coal India 10.6 % instead of 6.9).
    Profit per share x payout is a third, independent figure, so the one nearer to it
    is taken; without it, `paid` comes first. `payout` is a fraction."""
    p = num(price) or 0
    if p <= 0:
        return round(num(fallback) or 0, 4)
    known = [x for x in (num(paid), num(forward)) if x and x > 0]
    if not known:
        return round(num(fallback) or 0, 4)
    third = (num(payout) or 0) * (num(eps) or 0)
    best = min(known, key=lambda x: abs(x - third)) if third > 0 else known[0]
    return round(best / p * 100, 4)


# ── after a split or bonus (v17.26.1) ─────────────────────────────────────────
SPLIT_MIN = 1.4          # smaller changes in the number of shares are not looked at
LISTED_LONG = 240        # trading days: before that, the yearly ROE is from before the share sale
SPLIT_LOOKBACK = 400     # calendar days: a book value is at most a year old


def _vote(value, factor, other):
    """Which is right, `value` or value x factor? 1.0, factor, or None when `other`
    (the same ratio from the company's totals) lies between the two."""
    d = {f: abs(math.log(other / (value * f))) for f in (1.0, factor)}
    best = min(d, key=d.get)
    return best if d[best] <= 0.5 * max(d.values()) else None


def price_to_book(pb, share_factor=1.0, roe=None, earn_yield=None, de=None, debt=None, mcap=None):
    """(P/B, what was done: "" / "split" / "unknown").

    Yahoo divides today's price by a book value PER SHARE that can still count the old
    number of shares (JSWDULUX after its 1:10 split of 22-Oct-2026: 0.48 instead of 4.8,
    so a stock at a premium showed a margin of safety of +33 %). The company's totals do
    not depend on the number of shares:  P/B = ROE / earnings yield
    = market cap x D/E / debt.
      after a split  the totals decide between P/B and P/B x new shares per old share;
                     when they do not, the P/B is unknown
      otherwise      unknown when profit and totals agree with each other and both are
                     more than 2 times away from it (JSL 13.4 on 20-Jul-2026, about 3.2)
    Not from the yearly balance sheet (v17.26.2): after a share sale its equity is the old
    one. v17.26.1 used it and left out the right P/B of ORIENTCABL, listed a few months.
    roe and earn_yield in percent, de as a ratio, amounts in Rs crore."""
    pb, f = num(pb), num(share_factor) or 1.0
    if not pb or pb <= 0:
        return pb, ""
    pos = lambda *v: all(x is not None and x > 0 for x in v)
    roe, ey, de, debt, mcap = map(num, (roe, earn_yield, de, debt, mcap))
    profit = roe / ey if pos(roe, ey) else None
    total = mcap * de / debt if pos(mcap, de, debt) and de > 0.01 else None
    if not 1 / SPLIT_MIN < f < SPLIT_MIN:
        votes = {_vote(pb, f, x) for x in (total, profit) if x} - {None}
        if len(votes) != 1:
            return None, "unknown"
        v = votes.pop()
        return (pb, "") if v == 1.0 else (round(pb * v, 4), "split")
    if total and profit and max(total, profit) < 1.5 * min(total, profit) and (
            min(total, profit) > 2 * pb or max(total, profit) < pb / 2):
        return None, "unknown"
    return pb, ""


def price_to_earnings(pe, share_factor=1.0, ps=None, net_margin=None):
    """(P/E, "" / "split"). After a split the profit per share can lag in the same way;
    price / sales / net margin is the same ratio from totals. Kept when that is not clear."""
    pe, f, ps, nm = num(pe), num(share_factor) or 1.0, num(ps), num(net_margin)
    if not pe or pe <= 0 or 1 / SPLIT_MIN < f < SPLIT_MIN or not ps or not nm or ps <= 0 or nm <= 0:
        return pe, ""
    v = _vote(pe, f, ps / nm * 100)
    return (round(pe * v, 4), "split") if v not in (None, 1.0) else (pe, "")


# ── one trading day, one rating (v17.26.2) ────────────────────────────────────
STALE_MAX = 1.8          # a price note up to a week old: a larger change is a new share unit


def price_factor(close, price=None, pe=None, eps=None, fetched="", day=""):
    """close / Yahoo's price at the fetch; None when the two are not in the same share unit.

    Yahoo's P/E, P/B, P/S, market cap and yields use the price of the moment
    they are fetched: a live price in a run during market hours, or one up to 7 days old.
    The report is about the close of its trading day. On 31-Dec-2026 two runs for the same
    day differed only by that: PLAZACABLE 72 and BUY, then 68 and WATCHLIST.
    `price` is stored with the figures; for older notes it is P/E x profit per share.
    A change that no price can make (a fresh note more than 1.4 times away) is the morning
    of a split: Yahoo in new shares, the close in old ones, and nothing says which of
    Yahoo's figures have been changed over. Then none of them is used in that run."""
    c, p, pe, eps = num(close), num(price), num(pe), num(eps)
    noted = bool(p and p > 0)
    if not noted and pe and eps and abs(pe) < 500 and abs(eps) >= 1:     # below Rs 1 the rounding counts
        p = pe * eps
    if not c or not p or c <= 0 or p <= 0:
        return 1.0
    k = c / p
    if not noted:       # P/E and profit can be from two moments (POLICYBZR, 23-Sep-2026: 1.56)
        return k if 1 / SPLIT_MIN < k < SPLIT_MIN else 1.0
    most = SPLIT_MIN if str(fetched) > str(day) else STALE_MAX
    return k if 1 / most < k < most else None


def at_close(k, pe, pb, ps, fcf_yield, div_yield) -> tuple:
    """Yahoo's price-based figures at the day's close. A ratio held at its cap (500) says
    "not meaningful" and stays there. EV/EBITDA and PEG are not among them: on five days
    with two reports each (Aug-Dec 2026) Yahoo's figures for them did not follow the price,
    while all of these did."""
    x = lambda v, f, cap=500: v if k == 1.0 or not num(v) or abs(num(v)) >= cap else round(num(v) * f, 4)
    return x(pe, k), x(pb, k), x(ps, k), x(fcf_yield, 1 / k, 1e9), x(div_yield, 1 / k, 1e9)


# ── technical figures that could not be computed (v17.26.1) ───────────────────
def indicators(sma200, supertrend, adx, rsi, macd, stoch, mfi, obv, vwap, s1, s2, r1, r2, close=None) -> dict:
    """The stored technical row as shown and scored. The database keeps 0 for "could not
    be computed"; here it becomes "—", which every reader takes as neutral.
      no 20-day low / high   the row holds no indicators at all (fewer than 20 trading
                             days, RAJCC on 30-Dec-2026: RSI 0 was scored as very weak)
      low = high             20 days without any move: RSI, Stochastic and MFI say nothing
      ADX 0                  fewer than 28 trading days
    RSI, Stochastic and MFI can really be 0 (falling every day) and then stay 0."""
    r = lambda v: round(num(v) or 0, 2)
    known = r(s1) > 0 and r(r1) > 0
    moved = known and r(r1) > r(s1)
    c = num(close) or 0
    s2, r2 = r(s2), r(r2)
    return {
        "sma_200":     r(sma200) or UNKNOWN,
        "supertrend":  (supertrend or "NEUTRAL") if known else UNKNOWN,
        "adx":         r(adx) or UNKNOWN,
        "rsi":         r(rsi) if moved else UNKNOWN,
        "macd_signal": (macd or "NEUTRAL") if known else UNKNOWN,
        "stoch_k":     r(stoch) if moved else UNKNOWN,
        "mfi":         r(mfi) if moved else UNKNOWN,
        "obv_signal":  (obv or UNKNOWN) if known else UNKNOWN,
        "above_vwap":  (vwap or UNKNOWN) if known else UNKNOWN,
        "support_1":   r(s1) if known else UNKNOWN,
        "resist_1":    r(r1) if known else UNKNOWN,
        # Prior 52-week low / high. Once the price is through, it is no support /
        # resistance any more (v17.21: NTPC 315.55 against a price of 309).
        "support_2":   s2 if s2 and not 0 < c < s2 else UNKNOWN,
        "resist_2":    r2 if r2 and not c > r2 else UNKNOWN,
    }


def change_pct(closes, n):
    """% change of the last close against the n-th last one; "—" with fewer closes."""
    base = num(closes[-n]) if len(closes) >= n else None
    return round((float(closes[-1]) - base) / base * 100, 2) if base and base > 0 else UNKNOWN


def is_financial(sector) -> bool:
    """Banks, lenders, insurers. Debt is their raw material, so Altman Z,
    Beneish M, interest cover and net debt / EBITDA say nothing about them."""
    s = str(sector or "").lower()
    return any(k in s for k in _FINANCIAL)


def _far(a, b, factor, gap) -> bool:
    lo, hi = sorted((abs(a), abs(b)))
    return abs(a - b) > gap and (a * b <= 0 or hi > factor * lo)


def check_stock(st: dict, made: list | None = None) -> list:
    """Names of the figures that contradict each other. Each of them is replaced
    by "—", together with the number the score reads. `made` collects the
    comparisons that could be made at all."""
    out, made = [], [] if made is None else made
    if st.get("pb_unknown"):            # price_to_book(): the totals contradict it
        out.append("P/B")
    ey, pb = num(st.get("earnings_yield")), num(st.get("pb"))

    # ROE = earnings yield x P/B
    roe = num(st.get("roe"))
    if roe is not None and ey and ey > 0 and pb and pb > 0:
        made.append("ROE")
        if _far(roe, ey * pb, 2.0, 5.0):
            out.append("ROE")
            st["roe"], st["roe_num"] = UNKNOWN, 0

    # D/E = total debt / (market cap / P/B)
    de, debt, mcap = num(st.get("debt_equity")), num(st.get("total_debt")), num(st.get("mcap_cr"))
    if de is not None and debt is not None and mcap and mcap > 0 and pb and pb > 0:
        made.append("D/E")
        if _far(de, debt / (mcap / pb), 3.0, 0.15):
            out.append("D/E")
            st["debt_equity"] = UNKNOWN
            st.pop("de_ratio_num", None)

    # dividend yield = payout x earnings yield
    dy, pay = num(st.get("div_yield")), num(st.get("payout_ratio"))
    if dy is not None and pay and pay > 0 and ey and ey > 0:
        made.append("Div Yield")
        if _far(dy, pay * ey / 100, 1.5, 1.0):
            out.append("Div Yield")
            st["div_yield"] = UNKNOWN

    # one shareholder group cannot be counted twice
    pro, fii = num(st.get("promoter_pct")), num(st.get("fii_pct"))
    if pro is not None and fii is not None:
        made.append("FII %")
        if pro + fii > 100.5:
            out.append("FII %")
            st["fii_pct"] = st["public_float"] = UNKNOWN

    # today's close belongs inside its own 52-week range
    c, hi, lo = num(st.get("close")), num(st.get("high_52w")), num(st.get("low_52w"))
    if c and hi and lo:
        made.append("52W range")
        if not (lo * 0.98 <= c <= hi * 1.02):
            out.append("52W range")
            st["high_52w"] = st["low_52w"] = UNKNOWN
    return out


def check_all(stocks) -> dict:
    """Run check_stock on every stock and store the result in st["data_check"].
    Returns {"stocks": n, "ok": n, "flags": {symbol: [names]}, "compared": {name: n}}.
    A company figure (ROE, D/E, dividend yield) must have been compared for an "OK":
    in the first rehearsal of v17.26 a 0 stood where the profit yield belonged, nothing
    was compared, and the check reported 100 of 100 stocks as fine."""
    flags, ok, compared = {}, 0, {k: 0 for k in COMPARISONS}
    for st in stocks:
        made = []
        try:
            bad = check_stock(st, made)
        except Exception:                       # a check never stops a run
            bad = ["not checked"]
        for k in made:
            compared[k] += 1
        if bad:
            st["data_check"] = "Left out: " + ", ".join(bad)
            flags[str(st.get("symbol", "?"))] = bad
        elif set(made) & set(COMPARISONS[:3]):
            st["data_check"], ok = "OK", ok + 1
        else:
            st["data_check"] = NOT_COMPARED
    return {"stocks": len(stocks), "ok": ok, "flags": flags, "compared": compared}
