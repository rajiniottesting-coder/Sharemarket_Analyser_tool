"""
analysis/ownership_change.py — v17.24 · changes in promoter, FII and pledge

One place for every ownership CHANGE, computed after all holdings are loaded.
Rule: a change is shown only between two figures from the SAME source that are
about one quarter apart. Anything else is "—" (unknown), never a number.

  Promoter QoQ   NSE's own shareholding filings: the newest quarter minus the
                 quarter before it (read by fetch_nse_local.py, carried in
                 data/nse_snapshot.json). Yahoo's "insider" figure is not used:
                 on 130 dashboard stocks (Oct-Nov 2026) it was more than 1 point
                 away from the filing on 84 and more than 5 points on 30, and
                 Yahoo restating it looked like a promoter buying or selling.
  FII QoQ        Yahoo's institutional holding (FII + DII together, the only
                 free source) now, minus the same Yahoo figure stored 80-130
                 days ago. Before v17.24 a stock without such a row was compared
                 with its oldest row, of any age.
  DII QoQ        no free source -> "—".
  Pledge         NSE pledge % now against the NSE pledge % stored 80-130 days
                 ago. Before v17.24 the direction was computed before today's
                 pledge was loaded (0 against the old value), so once 90 days of
                 history existed every pledged stock read FALLING.

Pure Python, no I/O.
"""
from __future__ import annotations

import datetime as _dt

UNKNOWN = "—"
BASELINE_MIN_DAYS = 80
BASELINE_MAX_DAYS = 130
FILING_MAX_AGE_DAYS = 200      # an older "latest" filing says nothing about now
PLEDGE_STABLE_PP = 0.05        # smaller moves are rounding


def _num(v):
    """float(v) when v is a positive number, else None."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x > 0 else None


def filing_too_old(rec, today=None) -> bool:
    """True when the record's filing date is known and older than
    FILING_MAX_AGE_DAYS (ABBOTINDIA: the newest row NSE returned was Dec-2018)."""
    try:
        as_on = _dt.date.fromisoformat(str((rec or {})["as_on"])[:10])
    except (KeyError, TypeError, ValueError):
        return False
    return ((today or _dt.date.today()) - as_on).days > FILING_MAX_AGE_DAYS


def promoter_change(rec, today=None):
    """Promoter QoQ from one snapshot shareholding record; UNKNOWN when the
    record has no pair of consecutive filings, or the newest one is too old."""
    rec = rec or {}
    try:
        delta = float(rec["promoter_qoq"])
        _dt.date.fromisoformat(str(rec["as_on"])[:10])
    except (KeyError, TypeError, ValueError):
        return UNKNOWN
    if delta != delta or filing_too_old(rec, today):
        return UNKNOWN
    return round(delta, 2)


def level_change(current, baseline):
    c, b = _num(current), _num(baseline)
    return UNKNOWN if c is None or b is None else round(c - b, 2)


def pledge_direction(current, baseline):
    c, b = _num(current), _num(baseline)
    if c is None or b is None:
        return UNKNOWN
    if abs(c - b) < PLEDGE_STABLE_PP:
        return "STABLE"
    return "FALLING" if c < b else "RISING"


def apply_ownership_changes(stocks, baselines, share_records=None, today=None) -> dict:
    """Set promoter_qoq / fii_qoq / dii_qoq / pledge_direction on every stock.

    baselines      {symbol: {"fii_pct", "pledge_pct"}} stored 80-130 days ago
                   (data_bridge.get_historical_quarter_data)
    share_records  the snapshot's "shareholding" section, {} when not usable
    Returns how many stocks got a real value for each."""
    n = {"promoter": 0, "fii": 0, "pledge": 0}
    share_records, baselines = share_records or {}, baselines or {}
    for st in stocks:
        sym = str(st.get("symbol", "") or "").strip()
        base = baselines.get(sym) or {}
        st["promoter_qoq"] = promoter_change(share_records.get(sym), today)
        st["fii_qoq"] = level_change(st.get("fii_pct"), base.get("fii_pct"))
        st["dii_qoq"] = UNKNOWN
        # forensics_engine copies pledge_dir over pledge_direction on its re-run
        st["pledge_dir"] = st["pledge_direction"] = pledge_direction(
            st.get("pledge_pct"), base.get("pledge_pct"))
        n["promoter"] += st["promoter_qoq"] != UNKNOWN
        n["fii"] += st["fii_qoq"] != UNKNOWN
        n["pledge"] += st["pledge_dir"] != UNKNOWN
    return n
