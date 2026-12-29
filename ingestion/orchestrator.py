"""
orchestrator.py
SECTION 12B — Gate Check (v7 FINAL)
Single consolidated check at 04:30 IST next morning.
All 6 conditions must pass before ANY pipeline work begins.
"""

import os
import datetime
import pytz
import requests
import sqlite3
from dotenv import load_dotenv

try:
    # Normal use: `from ingestion.orchestrator import gate_check`
    from .holiday_calendar import ensure_holiday_calendar_fresh
except ImportError:
    # Fallback for direct execution: `python3 ingestion/orchestrator.py`
    from holiday_calendar import ensure_holiday_calendar_fresh

load_dotenv()

IST = pytz.timezone('Asia/Kolkata')

# ── SECTION 12C: NSE Holiday Calendar — auto-fetched, never hardcoded ────────
# The full year's holiday calendar is fetched once per pipeline run from
# https://www.nseindia.com/api/holiday-master?type=trading and cached in the
# market_holidays DB table. See ingestion/holiday_calendar.py for the fetch
# logic, fallback chain, and failure semantics.
#
# Cache lifecycle: per-year. When the API returns the new year's calendar
# (NSE typically publishes by mid-December), we wipe and reinsert that year's
# rows. Old years are retained for historical lookups.
#
# Cold-start safety: if the API fails AND no rows are cached for the target
# year, the calendar is "unknown" and NSE's price file decides (v17.25.1):
# there is no file for a day the market was closed, so a holiday still stops
# at C3, and a missing January calendar no longer stops trading days.


def _build_nse_bhav_url(target_date: datetime.date) -> str:
    """
    Correct NSE Bhav Copy URL format for the new archive CDN.
    No session cookie needed for HEAD checks on nsearchives domain.
    """
    ds = target_date.strftime("%Y%m%d")
    return (
        f"https://nsearchives.nseindia.com/content/cm/"
        f"BhavCopy_NSE_CM_0_0_0_{ds}_F_0000.csv.zip"
    )


def _build_bse_bhav_url(target_date: datetime.date) -> str:
    """
    Correct BSE Bhav Copy URL format: EQ{DDMMYY}_CSV.ZIP  (uppercase).
    """
    ds = target_date.strftime("%d%m%y").upper()
    return f"https://www.bseindia.com/download/BhavCopy/Equity/EQ{ds}_CSV.ZIP"


# v17.25.1: waits (seconds) before each look at NSE's file. On 24-Nov and
# 29-Dec-2026 one refused look plus one retry 30 s later cost the whole run,
# while other machines downloaded the same file the same day.
C3_WAITS = (0, 20, 40)


def _nse_file_state(url: str, timeout: int = 20) -> tuple[str, str]:
    """
    ("available" | "missing" | "refused", detail). HEAD first, then the same
    kind of GET the downloader makes, because a server can refuse one and
    answer the other. "missing" = NSE says there is no such file (404/410);
    anything else that is not the file is "refused".
    """
    from ingestion.harvester import NSE_HEADERS
    codes = []
    for method in ("HEAD", "GET"):
        try:
            with requests.request(method, url, headers=NSE_HEADERS, timeout=timeout,
                                  allow_redirects=True, stream=True) as r:
                codes.append(r.status_code)
                if r.status_code == 200 and (
                        method == "HEAD" or next(r.iter_content(2), b"") == b"PK"):
                    return "available", f"HTTP 200 ({method})"
        except Exception as exc:
            codes.append(type(exc).__name__)
    detail = "NSE answered " + " / ".join(str(c) for c in codes)
    return ("missing" if codes[-1] in (404, 410) else "refused"), detail


def _check_market_holiday(date_str: str, year: int) -> tuple[str, str | None, dict]:
    """
    C2 holiday check — three-state output.

    Returns:
      ("holiday",      <name>, calendar)   — confirmed holiday, skip the run
      ("trading_day",  None,   calendar)   — confirmed not a holiday, proceed
      ("unknown",      None,   {})         — calendar unknown (API fail + cache empty)
                                             → C3 decides (v17.25.1)

    Source of truth is the NSE holiday-master API, cached in market_holidays.
    See ingestion/holiday_calendar.py for the full fetch + fallback story.
    """
    calendar = ensure_holiday_calendar_fresh(year)
    if calendar is None:
        return ("unknown", None, {})
    if date_str in calendar:
        return ("holiday", calendar[date_str], calendar)
    return ("trading_day", None, calendar)


def gate_check() -> dict:
    """
    SECTION 12B: Single consolidated gate check.

    Schedule: runs at 04:30 IST the NEXT MORNING after market close.
    Target date = YESTERDAY (the trading day whose data we are processing).

    Reason for next-morning schedule:
    - NSE/BSE publish Bhav Copy after 18:00 IST but availability is
      uncertain (sometimes 18:10, sometimes 18:45, sometimes delayed).
    - Running at 04:30 IST next morning gives a guaranteed 10+ hour buffer
      ensuring files are always available before the pipeline starts.

    Returns dict: {"run": bool, "reason": str, "target_date": date,
                   "bse_available": bool, "log": list}, plus "retry": True when
    NSE's file could not be had, i.e. another machine may still get it.
    """
    now = datetime.datetime.now(IST)
    log = []

    # The trading day we are processing = yesterday (next-morning schedule)
    target_date = (now - datetime.timedelta(days=1)).date()
    target_str  = target_date.strftime("%Y-%m-%d")

    print(f"--- [Gate Check] Processing data for: {target_str} ---")

    # ── C1: Weekend Check ────────────────────────────────────────────────────
    if target_date.weekday() in [5, 6]:
        reason = f"SKIP: {target_str} is a weekend ({target_date.strftime('%A')}). No market data."
        log.append({"condition": "C1 Weekend", "status": "FAIL", "detail": reason})
        print(f"🛑 C1 FAIL: {reason}")
        return {"run": False, "reason": reason, "target_date": target_date,
                "bse_available": False, "log": log}
    log.append({"condition": "C1 Weekend", "status": "PASS", "detail": f"{target_date.strftime('%A')} is a weekday."})
    print("✅ C1 PASS: Weekday confirmed.")

    # ── C2: Market Holiday Check ─────────────────────────────────────────────
    holiday_status, holiday_name, _calendar = _check_market_holiday(target_str, target_date.year)

    if holiday_status == "holiday":
        reason = f"SKIP: {target_str} is a market holiday ({holiday_name})."
        log.append({"condition": "C2 Holiday", "status": "FAIL", "detail": reason})
        print(f"🛑 C2 FAIL: {reason}")
        return {"run": False, "reason": reason, "target_date": target_date,
                "bse_available": False, "log": log}

    if holiday_status == "unknown":
        # v17.25.1: no calendar for this year yet (first runs of January). NSE
        # publishes a price file only for days the market was open, so C3 decides.
        log.append({"condition": "C2 Holiday", "status": "UNKNOWN",
                    "detail": f"No holiday calendar for {target_date.year}; the price file decides."})
        print(f"⚠️  C2: no holiday calendar for {target_date.year} — NSE's price file (C3) decides.")
    else:
        log.append({"condition": "C2 Holiday", "status": "PASS",
                    "detail": f"{target_str} is not a holiday."})
        print("✅ C2 PASS: Not a market holiday.")

    # ── C3: NSE Bhav Copy File Availability ──────────────────────────────────
    nse_url = _build_nse_bhav_url(target_date)
    print(f"   C3 Checking NSE: {nse_url}")
    import time
    state, detail = "refused", ""
    for _wait in C3_WAITS:
        if _wait:
            print(f"   C3 {detail}. Next try in {_wait} seconds...")
            time.sleep(_wait)
        state, detail = _nse_file_state(nse_url)
        if state == "available":
            break

    if state != "available":
        # No calendar and no file: most likely a holiday, nothing to try again.
        closed = holiday_status == "unknown" and state == "missing"
        why = ("The market was most likely closed: NSE has no such file" if closed
               else "NSE has no such file" if state == "missing"
               else "NSE did not let this machine download it")
        reason = (f"SKIP: NSE Bhav Copy not available for {target_str}. "
                  f"{why} ({detail}, {len(C3_WAITS)} tries).")
        log.append({"condition": "C3 NSE File", "status": "FAIL", "detail": reason})
        print(f"🛑 C3 FAIL: {reason}")
        return {"run": False, "retry": not closed, "reason": reason, "target_date": target_date,
                "bse_available": False, "log": log}
    log.append({"condition": "C3 NSE File", "status": "PASS", "detail": nse_url})
    print("✅ C3 PASS: NSE Bhav Copy confirmed available.")

    # ── C4: BSE Bhav Copy — always attempt, never block pipeline ────────────
    # bseindia.com uses Cloudflare which blocks HTTP HEAD requests from
    # data-centre IPs (GitHub Actions). A HEAD check will always return False
    # here even when BSE data is genuinely available via the bse pip package
    # or cloudscraper. So we set bse_available=True and let the actual
    # download functions determine availability at runtime — they already
    # handle failure gracefully and fall back to NSE-only mode themselves.
    bse_url = _build_bse_bhav_url(target_date)
    print(f"   C4 BSE: {bse_url}")
    print("✅ C4 PASS: BSE download will be attempted at runtime (cloudscraper + bse package).")
    log.append({"condition": "C4 BSE File", "status": "PASS",
                "detail": "BSE download attempted at runtime — HEAD check skipped (Cloudflare)."})
    bse_ok = True   # Always attempt; download functions handle failure gracefully

    # REPLACE with just this one line:
    print("✅ C5 SKIP: No watchlist required. Screener runs on full NSE+BSE universe.")
    
    # ── ALL CONDITIONS PASSED ─────────────────────────────────────────────────
    log.append({"condition": "GATE RESULT", "status": "RUN_APPROVED",
                "detail": f"Processing {target_str}. BSE mode: {'NSE+BSE' if bse_ok else 'NSE-only'}."})
    print(f"✅ GATE APPROVED: Processing data for {target_str}.")
    return {
        "run": True,
        "reason": "All gate conditions passed.",
        "target_date": target_date,
        "bse_available": bse_ok,
        "log": log,
    }