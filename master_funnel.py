"""
master_funnel.py
SECTION 0–12: Master Pipeline Orchestrator (v7 FINAL)

Key fixes:
- Gate check runs FIRST — nothing else executes before it passes
- target_date comes from gate_check() result (yesterday's trading day)
- save_to_database called with keyword args matching fixed signature
- All stock dict key lookups use lowercase (matching standardize_to_v7_schema)
- Smart money DataFrames safely defaulted to empty DataFrame
- Analysis_Summary_Block_H populated from ai_analysis output
"""

import os
import glob
import datetime
import tempfile
import sys
import pytz
import pandas as pd
from pathlib import Path

# Section 1: System & Data Imports
from ingestion.orchestrator import gate_check
from ingestion.harvester import (
    download_nse_bhavcopy,
    download_nse_delivery,
    download_nse_sme_bhavcopy,
    download_nse_fo_participant_data,
)
from database.data_bridge import (
    save_to_database, check_data_integrity,
    get_historical_quarter_data,
    get_symbol_history, get_nifty_52w_high_from_db, get_nifty_close_from_db,
    get_today_consolidated_data, get_latest_fii_net_cash, get_nifty_200_sma,
    get_nifty_20d_sma,
    initialize_v7_tables,
)

# Section 0 & 3: Screening & Analytics
from screening.pre_screener import stage_1_filter, stage_2_fundamental_scorer
from screening.priority_ranker import get_top_candidates
from analysis import figure_check as _fig
from analysis.deep_value_probation import GOLD_MOS_MAX
from analysis.v7_analysis_engine import V7AnalysisEngine
from analysis.ownership_tracker import analyze_ownership_trends
from ingestion.instrument_type import instrument_type, COMPANY
from analysis.forensics_engine import ForensicsEngine
from analysis.rotation_engine import SectorRotationRadar
from database.db_maintenance import enforce_circular_queue
from analysis.intel_fetcher import fetch_latest_intelligence

# Section 7 & 8: AI & Formatting
from ai.ai_analyst import get_ai_analysis
from reporting.report_formatter import ReportFormatter


def _refresh_resilience_watch(stocks, market_regime, today_iso):
    """v17.5: refresh the bearish-regime resilience watchlist. Reference log.

    Called once per run, right after the market regime is determined.

    RULES (see gold_resilience_watch table comment in data_bridge.py):
      · Only acts on BEARISH days. On bullish days it does nothing but prune
        expired rows — the existing records simply age via their 30-day clock.
      · A stock QUALIFIES if its trailing 3-day return beats the Nifty's
        (rel_strength = stock_3d - nifty_3d > 0) AND it clears the streak
        floor. Qualifying resets its 30-day clock (last_qualified = today).
      · streak = qualifying bearish days within the last _RW_STREAK_WINDOW
        bearish days seen. A one-day pop (streak < _RW_STREAK_MIN) is NOT
        surfaced, but it still seeds a record so a genuine streak can build.
        Counted from the stored trading days (v17.26.2): a second run on one day
        used to add a day, and a bearish day without the stock was never counted.
      · Writes ONLY to gold_resilience_watch. Never touches gold_recommendations
        or gold_outcomes — this is a watchlist, not a position.
    """
    from database.data_bridge import (
        get_nifty_3d_return, get_resilience_watch_record, count_resilience_streaks,
        upsert_resilience_watch, prune_resilience_watch,
    )
    import datetime as _dt

    # Rolling 30-day retention self-cleans every run, bearish or not.
    _pruned = prune_resilience_watch(today_iso)

    if market_regime != "BEARISH":
        count_resilience_streaks(today_iso, _RW_STREAK_WINDOW, bearish=False)
        if _pruned:
            print(f"   🔶 Resilience watch: pruned {_pruned} expired (bullish day)")
        return

    _nifty_3d = get_nifty_3d_return(today_iso)
    try:
        _exp = (_dt.datetime.strptime(today_iso, "%Y-%m-%d").date()
                + _dt.timedelta(days=_RW_RETENTION_DAYS)).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        _exp = today_iso

    _added = _updated = 0
    for st in (stocks or []):
        try:
            _stock_3d = _sf(st.get("3d_roc", 0), 0)
        except (TypeError, ValueError):
            continue
        _rel = round(_stock_3d - _nifty_3d, 2)
        if _rel <= 0:
            continue                        # not outperforming — skip
        # v17.5.1: require a genuinely strong move, not merely "less bad than
        # the market". A stock down 0.2% while the Nifty fell 1.5% has positive
        # rel-strength but is still falling — not what this watchlist is for.
        if _stock_3d < _RW_MIN_ABS_RETURN:
            continue

        _sym = str(st.get("symbol", "") or "").strip()
        if not _sym:
            continue

        _prior = get_resilience_watch_record(_sym)
        # The days before hit_dates existed: only the first and the last are known.
        _days = set((_prior.get("hit_dates") or ",".join(
            str(_prior.get(k) or "") for k in ("first_added", "last_qualified"))).split(","))

        upsert_resilience_watch({
            "symbol": _sym,
            "company_name": str(st.get("company_name", "") or ""),
            "sector": str(st.get("sector", "") or ""),
            "composite_score": float(st.get("composite_score", 0) or 0),
            "first_added": _prior.get("first_added") or today_iso,
            "last_qualified": today_iso,
            "expiry_date": _exp,
            "last_stock_3d": _stock_3d,
            "last_nifty_3d": _nifty_3d,
            "last_rel_strength": _rel,
            "last_vol_ratio": float(st.get("vol_ratio", 0) or 0),
            "hit_dates": ",".join(sorted((_days | {today_iso}) - {""})[-_RW_STREAK_WINDOW:]),
            "last_checked_date": today_iso,
        })
        if _prior:
            _updated += 1
        else:
            _added += 1
    count_resilience_streaks(today_iso, _RW_STREAK_WINDOW)

    print(f"   🔶 Resilience watch: +{_added} new · {_updated} refreshed · "
          f"{_pruned} pruned · Nifty 3d {_nifty_3d:+.1f}%")


def cleanup_temp_files():
    """Section 12: Pre-pipeline physical file cleanup."""
    patterns = ["*.zip", "*.csv", "*.DAT"]
    for pattern in patterns:
        for filepath in glob.glob(pattern):
            try:
                os.remove(filepath)
            except Exception:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# BSE DOWNLOAD — singleton `bse` pip package client
# Replaces ALL direct-URL BSE harvester calls.
# One client opened at pipeline start, reused for bhav + delivery + sme,
# then closed in the finally block.  pip install bse
# ─────────────────────────────────────────────────────────────────────────────

_bse_client  = None
_bse_tmp_dir = None

BSE_COL_MAP = {
    # Classic BSE equity bhav copy columns
    'SC_CODE':    'bse_code',  'SC_NAME':     'symbol',    'SC_GROUP':  'sc_group',
    'OPEN':       'open',      'HIGH':        'high',       'LOW':       'low',
    'CLOSE':      'close',     'PREVCLOSE':   'prev_close', 'NO_OF_SHRS':'volume',
    'NET_TURNOV': 'turnover',  'ISIN_CODE':   'isin',       'LAST':      'last',
    'NO_TRADES':  'num_trades','SC_TYPE':     'sc_type',
    # UDiFF new-format BSE columns (post-2024)
    'FinInstrmId':'bse_code',  'TckrSymb':    'symbol',     'ClsPric':   'close',
    'OpnPric':    'open',      'HghPric':     'high',       'LwPric':    'low',
    'PrvsClsgPric':'prev_close','TtlTradgVol':'volume',     'TtlTrfVal': 'turnover',
    'ISIN':       'isin',
}


def _get_bse_client():
    global _bse_client, _bse_tmp_dir
    if _bse_client is not None:
        return _bse_client
    try:
        from bse import BSE
        _bse_tmp_dir = tempfile.mkdtemp(prefix="bse_live_")
        _bse_client  = BSE(download_folder=_bse_tmp_dir)
        print("✅ BSE client initialised (bse package)")
    except ImportError:
        print("❌ `bse` package not found — run: pip install bse")
        _bse_client = None
    except Exception as e:
        print(f"❌ BSE client init error: {e}")
        _bse_client = None
    return _bse_client


def _close_bse_client():
    global _bse_client, _bse_tmp_dir
    if _bse_client is not None:
        try:
            _bse_client.exit()
        except Exception:
            pass
        _bse_client = None
    if _bse_tmp_dir:
        try:
            import shutil
            shutil.rmtree(_bse_tmp_dir, ignore_errors=True)
        except Exception:
            pass
        _bse_tmp_dir = None


def _parse_bse_df(df):
    """Rename + coerce + filter BSE DataFrame. Returns clean df or None."""
    if df is None or df.empty:
        return None
    df = df.copy()
    df = df.rename(columns=BSE_COL_MAP)
    df.columns = [c.lower().strip() for c in df.columns]
    if 'symbol' not in df.columns and 'sc_name' in df.columns:
        df['symbol'] = df['sc_name']
    for col in ['open', 'high', 'low', 'close', 'volume', 'prev_close', 'turnover']:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
    for col in ['isin', 'bse_code']:
        if col not in df.columns:
            df[col] = ''
        else:
            df[col] = df[col].fillna('').astype(str).str.strip()
    if 'close' not in df.columns:
        return None
    df = df[df['close'] > 0]
    if 'symbol' in df.columns:
        df['symbol'] = df['symbol'].fillna('').astype(str).str.strip()
        df = df[df['symbol'].str.len() > 0]
    return df.reset_index(drop=True) if not df.empty else None


def _bse_bhav(target_date):
    """
    BSE equity bhav copy — 3-tier Cloudflare-resilient cascade.

    Tier 1: bse pip package          (works on most retail IPs)
    Tier 2: cloudscraper             (handles standard Cloudflare JS challenges)
    Tier 3: curl_cffi (chrome124)    (Chrome TLS fingerprint impersonation —
                                      defeats Cloudflare TLS fingerprinting that
                                      cloudscraper alone can't bypass on cloud
                                      runners; see utils/bse_diagnosis.py)

    Each tier is wrapped so a failure falls through to the next instead of
    aborting. Returns parsed DataFrame on success, None only after ALL tiers
    fail. A holiday/not-yet-published response from Tier 1 returns None
    immediately without trying Tiers 2/3.
    """
    import io as _io
    import zipfile as _zipfile

    # ── Tier 1: bse pip package ──────────────────────────────────────────
    client = _get_bse_client()
    if client is not None:
        try:
            fp = client.bhavcopyReport(
                date=datetime.datetime.combine(target_date, datetime.datetime.min.time()),
                folder=_bse_tmp_dir,
            )
            if fp is not None and Path(fp).exists():
                df = pd.read_csv(fp)
                try:
                    os.remove(fp)
                except Exception:
                    pass
                parsed = _parse_bse_df(df)
                if parsed is not None and not parsed.empty:
                    print(f"✅ BSE Bhav downloaded via bse package: {len(parsed)} records for {target_date}")
                    return parsed
        except (RuntimeError, FileNotFoundError):
            # Holiday / not yet published — definitive negative, do NOT try other tiers.
            return None
        except Exception as e:
            # Network / Cloudflare error — fall through to next tier.
            print(f"⚠️  BSE bhav (bse package) failed: {type(e).__name__}: {e} — trying cloudscraper...")

    # Build candidate URLs for direct download (multiple BSE filename formats)
    ds6  = target_date.strftime("%d%m%y").upper()      # e.g. 270426
    ds8  = target_date.strftime("%Y%m%d")              # e.g. 20260427
    ds8b = target_date.strftime("%d%m%Y")              # e.g. 27042026
    bse_urls = [
        f"https://www.bseindia.com/download/BhavCopy/Equity/EQ{ds6}_CSV.ZIP",
        f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{ds8}_F_0000.CSV.ZIP",
        f"https://www.bseindia.com/download/BhavCopy/Equity/EQ{ds8b}_CSV.ZIP",
    ]
    bse_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) '
                      'Chrome/124.0.0.0 Safari/537.36',
        'Referer':    'https://www.bseindia.com/',
        'Accept':     'application/zip,application/octet-stream,*/*',
    }

    def _try_zip_response(content):
        """Parse a ZIP response into a clean BSE DataFrame, or None."""
        if not content or len(content) < 500:
            return None
        try:
            with _zipfile.ZipFile(_io.BytesIO(content)) as z:
                csv_files = [f for f in z.namelist() if f.upper().endswith('.CSV')]
                if not csv_files:
                    return None
                df = pd.read_csv(z.open(csv_files[0]))
                return _parse_bse_df(df)
        except Exception:
            return None

    # ── Tier 2: cloudscraper ─────────────────────────────────────────────
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        # Warmup: visit the BSE bhav copy page so cookies are populated
        try:
            scraper.get(
                "https://www.bseindia.com/markets/equity/eqreports/equitydebcopy.aspx",
                headers=bse_headers, timeout=12)
        except Exception:
            pass
        for url in bse_urls:
            try:
                r = scraper.get(url, headers=bse_headers, timeout=30)
                if r.status_code == 200:
                    parsed = _try_zip_response(r.content)
                    if parsed is not None and not parsed.empty:
                        print(f"✅ BSE Bhav downloaded via cloudscraper: {len(parsed)} records for {target_date}")
                        return parsed
            except Exception:
                continue
    except ImportError:
        print("⚠️  cloudscraper not installed — skipping Tier 2.")
    except Exception as e:
        print(f"⚠️  cloudscraper tier failed: {type(e).__name__}: {e}")

    # ── Tier 3: curl_cffi (Chrome TLS impersonation) ─────────────────────
    try:
        from curl_cffi import requests as cf_req
        s = cf_req.Session(impersonate="chrome124")
        try:
            s.get(
                "https://www.bseindia.com/markets/equity/eqreports/equitydebcopy.aspx",
                headers=bse_headers, timeout=12)
        except Exception:
            pass
        for url in bse_urls:
            try:
                r = s.get(url, headers=bse_headers, timeout=30)
                if r.status_code == 200:
                    parsed = _try_zip_response(r.content)
                    if parsed is not None and not parsed.empty:
                        print(f"✅ BSE Bhav downloaded via curl_cffi: {len(parsed)} records for {target_date}")
                        return parsed
            except Exception:
                continue
    except ImportError:
        print("⚠️  curl_cffi not installed — skipping Tier 3. "
              "Run: pip install curl_cffi")
    except Exception as e:
        print(f"⚠️  curl_cffi tier failed: {type(e).__name__}: {e}")

    # All tiers exhausted — pipeline will continue in NSE-only mode.
    print(f"❌ BSE Bhav unavailable for {target_date} after all tiers (bse / cloudscraper / curl_cffi).")
    return None


def _bse_delivery(target_date):
    """
    BSE delivery report — via bse package.
    Validates the downloaded file actually contains delivery percentage data.
    If bse.deliveryReport() returns a bhav copy instead (wrong format),
    returns None so the pipeline isn't contaminated with duplicate price rows.
    """
    client = _get_bse_client()
    if client is None:
        return None
    try:
        fp = client.deliveryReport(
            date=datetime.datetime.combine(target_date, datetime.datetime.min.time()),
            folder=_bse_tmp_dir,
        )
        if fp is None or not Path(fp).exists():
            return None
        df = pd.read_csv(fp)
        try:
            os.remove(fp)
        except Exception:
            pass
        df.columns = [c.lower().strip() for c in df.columns]
        # Validate: must have a delivery-percentage column.
        # If the file has OHLC price columns but no delivery column,
        # the bse package returned a bhav copy — discard it.
        _deliv_cols = {"delivery_pct", "deliv_per", "deliv_qty",
                       "net_delivery", "delivery_quantity", "deliveryquantity",
                       "delivery_%", "del_qty", "del_per"}
        if not (_deliv_cols & set(df.columns)):
            return None   # not a delivery file — discard silently
        print(f"✅ BSE Delivery downloaded: {len(df)} records for {target_date}")
        return df
    except (RuntimeError, FileNotFoundError):
        return None
    except Exception as e:
        print(f"⚠️  BSE delivery error {target_date}: {type(e).__name__}: {e}")
        return None


def _bse_sme(target_date):
    """BSE SME bhav — best-effort via harvester (non-critical)."""
    try:
        from ingestion.harvester import download_bse_sme_bhavcopy
        return download_bse_sme_bhavcopy(target_date)
    except Exception:
        return None


def _sf(val, default=0.0):
    """Safe float — handles '—', None, '', and non-numeric strings."""
    if val is None or val == "" or val == "—" or val == "--":
        return float(default)
    try:
        return float(val)
    except (ValueError, TypeError):
        return float(default)


# ──────────────────────────────────────────────────────────────────────────────
# v14.6 / v14.7: MULTI-FACTOR SL/T1/T2/T3 DERIVATION
# ──────────────────────────────────────────────────────────────────────────────
# Pre-v14.6: SL = CMP * 0.93 (fixed -7%), T1 = CMP * 1.125 (fixed +12.5%).
# Every position got identical levels regardless of volatility/cap/sector/
# horizon. User reported routine -7% SL hits on mid/small caps where 7% is
# within normal ATR noise.
#
# v14.6: SL/T1/T2/T3 from ATR (volatility) + cap fallback + horizon multiplier
# + sector adjustment (3-tier high/neutral/low) + CFV upside + support floor.
#
# v14.7 enhancements over v14.6 (all backwards-compatible; missing data falls
# back to v14.6-equivalent behavior):
#   1. 5-tier sector system (very-high/high/neutral/low/very-low) — replaces
#      binary classification. Captures more nuance (e.g. Realty +0.6 ≠ Metals +0.3).
#   2. ATR-percentile regime detection — current 14-day ATR compared to its
#      1-year baseline (252 trading days since v15.0.1/v15.3; the original
#      v14.7 window was 60 days). High regime (current > 1.2× baseline) widens SL +10%; low
#      regime (< 0.8× baseline) tightens SL -10%.
#   3. Volume-confirmed support — support1 only used as SL floor if recent
#      volume is elevated (vol_ratio ≥ 1.2, proxy for real buying interest).
#      Filters random lows that have no volume conviction.
#
# Targets (v17.8.1, current): a single Target = regime multiplier × SL
# (1.3 calm / 1.5 normal / 1.8 volatile) with a 50% sanity ceiling — see
# _V14_6_TARGET_RR_BY_REGIME below. The v14.6 rule (1.5:1 floor scaled by CFV
# upside, horizon caps) is gone. T2/T3 survive only as dormant spacing
# multiples (T1×1.35, T2×1.35) so the schema stays intact.
#
# Honest grading: B+ (v14.6) → A- (v14.7) on technical-rigor scale. True A
# would require walk-forward backtested multipliers, which need data we
# don't have. v14.7 is smarter heuristics — same family of approach, just
# more granular and context-aware.

# v14.7: 5-tier sector classification (replaces v14.6 binary)
_V14_7_SECTOR_TIER = {
    # Very-high volatility: micro-cap dominated, news-driven, low liquidity
    'Realty':            0.60,  'Real Estate':       0.60,
    'Sugar':             0.60,  'Aviation':          0.60,
    # High volatility: cyclical, leverage-sensitive
    'PSU Bank':          0.30,  'Metals':            0.30,
    'Iron & Steel':      0.30,  'Coal':              0.30,
    'Power':             0.30,  'Capital Markets':   0.30,
    'Defence':           0.30,  'Capital Goods':     0.30,
    # Low volatility: stable demand, established business models
    'Banking':          -0.20,  'IT - Services':    -0.20,
    'Auto':             -0.20,  'Auto Components':  -0.20,
    'Chemicals':        -0.20,
    # Very-low volatility: defensive sectors
    'FMCG':             -0.35,  'Pharmaceuticals':  -0.35,
    'Healthcare':       -0.35,  'Utilities':        -0.35,
    'Consumer Goods':   -0.35,  'Personal Products':-0.35,
    'Telecom':          -0.35,  'Insurance':        -0.35,
    # All other sectors default to 0 (neutral)
}

_V14_6_CAP_ATR_FALLBACK = {'LARGE': 2.0, 'MID': 2.8, 'SMALL': 4.0, 'MICRO': 5.5}
_V14_6_CAP_DEFAULT_ATR  = 3.0
_V14_6_HORIZON_SL_MULT  = {'SHORT TERM': 2.5, 'POSITIONAL': 3.5, 'LONG TERM': 5.0}
_V14_6_SL_MIN_PCT = 4.5    # never tighter (avoid whipsaw)
# v17.0 Fix 4: separate SL cap for SHORT TERM picks.
# Performance audit (31 closed positions, Jul 2026): SHORT TERM SL hits
# averaged -8.7% loss. Positional picks need wider SL (longer horizon,
# more room to breathe). Short-term picks (30-day window) should be cut
# faster — using 7% max prevents the -15% BSOFT-class losses on short bets.
_V17_SHORT_TERM_SL_MAX_PCT = 7.0   # SHORT TERM never wider than -7%

# ── v17.5.1 regime gate tolerance ──────────────────────────────────────────
# Spot may sit up to this % BELOW the 20-day SMA and still count as NEUTRAL
# (Gold allowed). Only a deeper gap = genuine downtrend = BEARISH = suppressed.
# 2.0% brackets normal chop and early-recovery lag without opening the gate in
# a real selloff (where spot runs 4-8%+ under a falling average).
_REGIME_TOLERANCE_PCT = 2.0

# ── v17.5 resilience watchlist tuning ──────────────────────────────────────
_RW_RETENTION_DAYS = 30    # rolling window from last_qualified before age-out
_RW_STREAK_WINDOW  = 5     # streak measured over last N bearish days seen
_RW_STREAK_MIN     = 2     # surfaced in Excel only when streak_hits >= this
_RW_MIN_ABS_RETURN = 5.0   # v17.5.1: stock's own 3d return must be >= this %.
                           # Rel-strength alone let "less bad than the market"
                           # names (e.g. -0.2% vs Nifty -1.5%) onto the list;
                           # this floor keeps it to genuine strong movers.
# v15.1: SL_MAX raised from 12.0% to 15.0% to preserve multi-factor differentiation.
# Investigation in v15.0 production output (12 May 2026, 100 stocks): 44/100 stocks
# hit the 12% cap and showed IDENTICAL -12% SL, defeating the per-stock formula.
# Root cause math: Indian small/mid caps have ATR-14 of ~3-5% of CMP (vs US large
# cap ~1-2%). POSITIONAL mult 3.5× and small-cap fallback 4% give raw SL of
# 14-17.5% on the typical Indian mid/small cap, clamped to 12% — losing
# differentiation. Raising to 15% gives genuine breathing room while still
# capping catastrophic loss. Multi-factor inputs now produce a real spread:
#   Banking large-cap @ 2% ATR : ~6.6%
#   FMCG mid-cap     @ 3% ATR : ~9.5%
#   Auto small-cap   @ 4% ATR : ~12.6%
#   Realty small-cap @ 4% ATR : 15.0% (capped)
# Verified production target: 70%+ of stocks should now show SL in the
# 6-13% range (real differentiation) instead of 44% all stacked at -12%.
_V14_6_SL_MAX_PCT = 15.0   # never wider (caps risk per trade)
# ── v17.8: REGIME-AWARE TARGET R:R MULTIPLIER (LIVE) ─────────────────────────
# T1's risk/reward floor. Previously a flat 1.5×. Now varies with the stock's
# OWN volatility regime (the same current-14 vs 252-day-baseline ATR regime
# the SL engine already computes as regime_label):
#   calm/low regime   → tighter 1.3×  (low vol → a modest target is realistic)
#   normal regime     → 1.5×          (unchanged baseline)
#   high/volatile     → wider 1.8×    (high vol → give the target room to breathe)
# NOTE (per owner decision, v17.8): these three values (1.3/1.5/1.8) are
# STARTING estimates, not yet validated against closed-trade outcomes. Once
# ~20-30 picks have closed, review hit-rate by regime band and tune these.
# _V14_6_RR_MIN_T1 is retained as the 'normal' value so all existing references
# and tests that use it continue to resolve to the baseline 1.5×.
_V14_6_RR_MIN_T1  = 1.5    # normal-regime R:R floor (baseline; see map below)
_V14_6_TARGET_RR_BY_REGIME = {
    "low":     1.3,   # calm  — tighter, realistic target
    "neutral": 1.5,   # baseline (regime_label defaults to 'neutral')
    "normal":  1.5,   # alias, in case future code emits 'normal'
    "high":    1.8,   # volatile — wider target
}
_V14_6_TARGET_RR_DEFAULT = 1.5   # fallback if regime_label is unrecognised
_V14_6_TARGET_SANITY_CEILING_PCT = 50.0   # v17.8.1: guard vs broken-ATR only

def _refresh_risk_guard(stock: dict) -> None:
    """Section 3H guard (v12.9) on the latest pledge / Altman Z / Beneish M.

    The first pass runs before the pledge snapshot (5A.3b) and the forensics
    re-run (5A.5), so on its own it never sees a pledge above 20 %.
    """
    pledge  = _sf(stock.get("pledge_pct"), 0)
    altman  = _sf(stock.get("altman_z"), 0)
    beneish = _sf(stock.get("beneish_m"), 0)
    reasons = []
    if pledge > 20:
        reasons.append("Pledge > 20%")
    if altman != 0 and altman < 1.81:
        reasons.append("Altman Z < 1.81")
    # v16.4: -1.78 = Beneish's "likely manipulation" cutoff (see pre_screener rule 3).
    if beneish != 0 and beneish > -1.78:
        reasons.append("Beneish M > -1.78")
    stock["spike_suppressed"] = stock["risk_flag_active"] = bool(reasons)
    stock["guard_reasons"]    = ", ".join(reasons)


# v17.21: version of the Gold gates + trade-plan rules stamped on every logged
# pick (gold_recommendations.rule_version). When a rule that changes WHICH
# stocks are picked or HOW they are traded changes, bump this instead of
# running reset_performance_tracking.py — the Performance sheet then shows
# old and new rules side by side (BY RULE VERSION). Two resets (31-Aug and
# 17-Sep-2026) deleted 26 open picks whose outcomes were never measured.
GOLD_RULE_VERSION = "v17.28"

# v17.22.2: gap-fill downloads missed trading days once at least this many
# are missing (NSE holidays excluded). Was 2 weekdays before v17.22.2, so a
# single skipped day was never filled — its bar stayed missing for good, and
# the outcome tracker walked straight past it.
GAP_FILL_MIN_DAYS = 1

# v14.7: Regime detection thresholds (ratio of current ATR to baseline ATR)
_V14_7_REGIME_HIGH_THRESHOLD = 1.20  # current > 1.20× baseline → high-vol regime
_V14_7_REGIME_LOW_THRESHOLD  = 0.80  # current < 0.80× baseline → low-vol regime
_V14_7_REGIME_SL_ADJ_HIGH    = 1.10  # widen SL by 10% in high regime
_V14_7_REGIME_SL_ADJ_LOW     = 0.90  # tighten SL by 10% in low regime

# v14.7: Volume confirmation threshold (recent volume / 50-day avg)
_V14_7_VOL_CONFIRM_RATIO = 1.20  # vol_ratio ≥ 1.20 → support is volume-confirmed


def _compute_sl_t_v14_6(cmp_price, atr_14, cfv, cap_category, sector,
                        time_horizon, support1=None,
                        baseline_atr_pct=None, vol_ratio=None,
                        days_to_earnings=None):
    """Multi-factor SL/T1/T2/T3 derivation.

    v14.6 inputs: cmp_price (required, > 0), atr_14, cfv, cap_category,
    sector, time_horizon, support1.

    v14.7 inputs (backwards-compatible — missing → v14.6 behavior):
      baseline_atr_pct: 1-year (252-trading-day) average ATR as percentage of
                        CMP. Used for regime detection. If missing, no
                        regime adjustment.
      vol_ratio: today's volume / 50-day avg volume. Used to confirm support
                 level is "real" (volume-backed). If missing or < 1.20,
                 support floor is not applied.

    v15.0 inputs:
      days_to_earnings: calendar days until next quarterly results announcement.
                        If 0-5 days, SL is widened 20% to account for elevated
                        pre-earnings volatility. None/missing → no adjustment.

    Function name kept as _compute_sl_t_v14_6 for backwards compatibility
    with existing imports (test suite imports this name).

    Returns dict with stop_loss, t1, t2, t3, *_pct, rr_t1, regime,
    support_used, earnings_widened.
    """
    if not cmp_price or cmp_price <= 0:
        return {'stop_loss': 0, 't1': 0, 't2': 0, 't3': 0,
                'sl_pct': 0, 't1_pct': 0, 't2_pct': 0, 't3_pct': 0,
                'rr_t1': 0, 'regime': 'unknown', 'support_used': False,
                'earnings_widened': False}

    # ── SL: ATR × horizon × sector × regime ──
    if atr_14 and atr_14 > 0:
        atr_pct = (atr_14 / cmp_price) * 100
    else:
        atr_pct = _V14_6_CAP_ATR_FALLBACK.get(
            (cap_category or '').upper(), _V14_6_CAP_DEFAULT_ATR
        )

    h_mult = _V14_6_HORIZON_SL_MULT.get(time_horizon, 3.5)

    # v14.7: 5-tier sector lookup (replaces v14.6 binary)
    sector_adj = _V14_7_SECTOR_TIER.get(sector, 0.0)

    # v14.7: regime detection
    regime_mult = 1.0
    regime_label = 'neutral'
    if baseline_atr_pct and baseline_atr_pct > 0:
        ratio = atr_pct / baseline_atr_pct
        if ratio >= _V14_7_REGIME_HIGH_THRESHOLD:
            regime_mult = _V14_7_REGIME_SL_ADJ_HIGH
            regime_label = 'high'
        elif ratio <= _V14_7_REGIME_LOW_THRESHOLD:
            regime_mult = _V14_7_REGIME_SL_ADJ_LOW
            regime_label = 'low'

    raw_sl_pct = atr_pct * (h_mult + sector_adj) * regime_mult

    # v14.7: Volume-confirmed support floor
    # Support level only counts as SL floor if recent volume confirms it.
    # Uses vol_ratio (today's vol / 50-day avg) as a proxy for "is there
    # real buying interest at this level". This is a simpler-than-ideal
    # proxy (true volume-at-support would need date-level lookup), but
    # captures the spirit: a support level no one is defending is weak.
    support_used = False
    if support1 and 0 < support1 < cmp_price:
        if vol_ratio and vol_ratio >= _V14_7_VOL_CONFIRM_RATIO:
            sl_floor_pct = ((cmp_price - support1) / cmp_price) * 100 + 0.5
            raw_sl_pct = max(raw_sl_pct, sl_floor_pct)
            support_used = True
        # else: support exists but not volume-confirmed → skip floor

    sl_pct = max(_V14_6_SL_MIN_PCT, min(_V14_6_SL_MAX_PCT, raw_sl_pct))

    # v17.0 Fix 4: Tighter SL cap for SHORT TERM picks.
    # Short-term trades run only 30 days — less time for a thesis to play out,
    # so we accept less heat. Cap at 7% to prevent large losses on quick bets.
    # Applied BEFORE earnings widening so the cap still holds in earnings season.
    if (time_horizon or "").upper() == "SHORT TERM":
        sl_pct = min(_V17_SHORT_TERM_SL_MAX_PCT, sl_pct)

    # v15.0: Earnings-near widening — if quarterly results are within 5 calendar
    # days, widen SL by 20% to account for elevated pre/post-earnings volatility.
    # Stocks routinely move 5-15% on earnings day; standard SL would whipsaw out.
    # For SHORT TERM picks, cap earnings-widened SL at 9% (7% × 1.2 + small buffer).
    earnings_widened = False
    if days_to_earnings is not None and 0 <= days_to_earnings <= 5:
        _earnings_cap = 9.0 if (time_horizon or "").upper() == "SHORT TERM" \
                        else _V14_6_SL_MAX_PCT
        sl_pct = min(_earnings_cap, sl_pct * 1.20)
        earnings_widened = True

    stop_loss = round(cmp_price * (1 - sl_pct / 100), 2)

    # ── CFV upside ──
    upside_pct = ((cfv - cmp_price) / cmp_price * 100) \
                 if (cfv and cfv > cmp_price) else 0

    # ── Targets: PURE REGIME × SL (v17.8.1) ──────────────────────────────
    # OWNER DECISION (v17.8.1): the target is now purely regime_multiplier × SL.
    # Fair-value (CFV) anchoring and the horizon cap were REMOVED — the owner
    # found fair-value unreliable and wants a target that is a clean multiple of
    # the (already regime-adjusted) stop. Running as LIVE for a 30-day trial;
    # if hit-rate / net P&L do not improve, revert to the max(floor, CFV) logic.
    #
    #   regime_multiplier: 1.3 calm / 1.5 normal / 1.8 volatile (tune after ~30 closes)
    #   Target = multiplier × SL, then a single 50% SANITY CEILING to guard against
    #   broken-ATR inputs producing an absurd target (NOT the old +10%/+20% cap).
    #   SL logic is completely unchanged. T2/T3 are dormant (hidden from the sheet)
    #   and kept only as spacing multiples so the schema/columns stay intact.
    _target_rr = _V14_6_TARGET_RR_BY_REGIME.get(regime_label, _V14_6_TARGET_RR_DEFAULT)
    t1_pct = _target_rr * sl_pct

    # Single high sanity ceiling — catches computational absurdities only.
    if t1_pct > _V14_6_TARGET_SANITY_CEILING_PCT:
        t1_pct = _V14_6_TARGET_SANITY_CEILING_PCT

    # T2/T3 are hidden from the Performance sheet (v17.8) but retained in the
    # DB/tracker. Derive them as simple spacing multiples of the live T1 so the
    # dormant columns hold sane, ordered values. Also ceiling-clamped.
    t2_pct = min(t1_pct * 1.35, _V14_6_TARGET_SANITY_CEILING_PCT)
    t3_pct = min(t2_pct * 1.35, _V14_6_TARGET_SANITY_CEILING_PCT)
    # Guarantee strict ordering even if the ceiling flattened them.
    if t2_pct <= t1_pct:
        t2_pct = t1_pct + 0.01
    if t3_pct <= t2_pct:
        t3_pct = t2_pct + 0.01
    t1 = round(cmp_price * (1 + t1_pct / 100), 2)
    t2 = round(cmp_price * (1 + t2_pct / 100), 2)
    t3 = round(cmp_price * (1 + t3_pct / 100), 2)
    rr_t1 = t1_pct / sl_pct if sl_pct > 0 else 0

    # v15.4 NOTE: v15.3's "tax-aware T1/T2/T3 nudge" was WITHDRAWN here.
    # Reason: inflating exit targets by 5% to compensate for STCG is not
    # how institutional portfolios actually handle tax. Real practice:
    # treat SL/T as the trade plan (chosen for market-structure reasons),
    # manage tax at portfolio level (loss harvesting, LTCG threshold
    # timing). Inflating T1 would have materially hurt hit rate without
    # benefit. See CHANGES.md (v15.4) for full rationale.

    return {
        'stop_loss': stop_loss, 't1': t1, 't2': t2, 't3': t3,
        'sl_pct': round(sl_pct, 2), 't1_pct': round(t1_pct, 2),
        't2_pct': round(t2_pct, 2), 't3_pct': round(t3_pct, 2),
        'rr_t1': round(rr_t1, 2),
        'regime': regime_label, 'support_used': support_used,
        'earnings_widened': earnings_widened, 'atr_pct': round(atr_pct, 2),
    }


def _alloc_for_log(stock: dict, open_positions=None):
    """v17.21: size a Gold pick at LOG time, against the open positions as
    they are at that moment (the day's earlier picks are already inserted).

    Section 6 sizes every stock against the open positions as they were
    BEFORE today's picks were logged, so two picks in one sector on the same
    day were each given the full sector headroom: on 14-Oct-2026 CANTABIL
    (14.3%) and HEROMOTOCO (11.6%) joined MARUTI (15.0%) and Consumer
    Cyclical reached 40.9% against the 30% cap.
    Returns (alloc_pct, rationale) or (None, None) when the SL is unusable."""
    try:
        cmp_ = float(stock.get("close", 0) or 0)
        sl_ = float(stock.get("stop_loss", 0) or 0)
    except (TypeError, ValueError):
        return None, None
    if cmp_ <= 0 or not (0 < sl_ < cmp_):
        return None, None
    from risk.correlation_aware_sizing import compute_for_stock_dict
    return compute_for_stock_dict(stock, sl_pct=(cmp_ - sl_) / cmp_ * 100.0,
                                  open_positions=open_positions)


def _apply_tracked_levels(df, stocks, open_levels, today_iso: str) -> int:
    """v17.21: a stock that is already held (an OPEN recommendation logged
    BEFORE today) shows the trade plan the tracker uses — entry range, stop,
    Target, horizon and logged allocation — on every sheet, instead of levels
    re-computed from today's price. Levels are frozen at log time (rule 19),
    so the re-computed ones were never the ones being tracked: on
    19-Oct-2026 the Gold sheet showed MARUTI with SL ₹10,612 / Target ₹12,769
    / 1% while the tracked trade had SL ₹10,494 / Target ₹12,221 / 15%.

    Updates the DataFrame `df` (ExcelGeneratorV6.df) and the matching dicts in
    `stocks` in place. Returns the number of symbols updated. Gold gates read
    none of these fields, so the Gold result cannot change."""
    if df is None or getattr(df, "empty", True) or not open_levels:
        return 0
    held = {}
    for r in open_levels:
        sym = str(r.get("symbol", "") or "").strip()
        if sym and str(r.get("recommendation_date", ""))[:10] < today_iso:
            held[sym] = r
    if not held or "symbol" not in df.columns:
        return 0

    def _f(v):
        try:
            x = float(v)
            return x if x == x else 0.0
        except (TypeError, ValueError):
            return 0.0

    by_sym = {}
    for s in (stocks or []):
        by_sym.setdefault(str(s.get("symbol", "") or "").strip(), []).append(s)
    changed = 0
    for idx in df.index:
        sym = str(df.at[idx, "symbol"] or "").strip()
        r = held.get(sym)
        if r is None:
            continue
        upd = {}
        lo, hi = _f(r.get("entry_low")), _f(r.get("entry_high"))
        if lo > 0 and hi > 0:
            upd["entry_range"] = f"{round(lo, 1)}–{round(hi, 1)}"
        for k in ("stop_loss", "t1", "t2", "t3"):
            if _f(r.get(k)) > 0:
                upd[k] = round(_f(r.get(k)), 2)
        if str(r.get("time_horizon", "") or "").strip():
            upd["horizon"] = str(r["time_horizon"]).strip()
        _alloc = _f(r.get("suggested_alloc_pct"))
        if _alloc > 0:
            upd["suggested_alloc_pct"] = round(_alloc, 1)
        _why = str(r.get("alloc_rationale", "") or "").strip()
        _since = str(r.get("recommendation_date", ""))[:10]
        upd["alloc_rationale"] = (f"Held since {_since} — tracked levels"
                                  + (f" · {_why}" if _why and _why != "—" else ""))
        upd["held_since"] = _since
        for k, v in upd.items():
            if k not in df.columns:
                df[k] = None
            df.at[idx, k] = v
        for s in by_sym.get(sym, []):
            s.update(upd)
        changed += 1
    return changed


# v17.22.4: every closed outcome type, for looking up positions the tracker
# closed in this run.
_CLOSED_OUTCOMES = ("T1_HIT", "T2_HIT", "T3_HIT", "SL_HIT", "TRAIL_SL", "EXPIRED")
_OUTCOME_WORDS = {"T1_HIT": "Target hit", "T2_HIT": "Target hit", "T3_HIT": "Target hit",
                  "SL_HIT": "stop hit", "TRAIL_SL": "trailing stop hit", "EXPIRED": "expired"}


def _rec_key(r) -> tuple:
    """(symbol, recommendation date) — the key of one recommendation."""
    return (str(r.get("symbol", "") or "").strip(),
            str(r.get("recommendation_date", "") or "")[:10])


def _note_closed_this_run(df, stocks, closed_rows) -> int:
    """v17.22.4: a stock whose open position the tracker closed in THIS run is
    no longer held, so it keeps the levels computed from today's price (the
    held levels are applied after the tracker), and its Sizing Rationale says
    what happened. It is not logged as a new pick today — the logging hook ran
    while the position was still open (first appearance only; the replay
    treats a re-pick on the closing day the same way) — so the next run logs
    it if it still qualifies.

    Before v17.22.4 the held levels were applied before the tracker: on
    25-Nov-2026 HEROMOTOCO's 14-Oct position hit its Target in the run, yet
    the Gold sheet still showed it as "Held since 2026-10-14" with the old
    Target ₹5,668.77 below the CMP ₹5,751.5.

    Updates `df` (ExcelGeneratorV6.df) and the matching dicts in `stocks` in
    place. Returns the number of symbols annotated."""
    if df is None or getattr(df, "empty", True) or not closed_rows or "symbol" not in df.columns:
        return 0

    def _f(v):
        try:
            x = float(v)
            return x if x == x else 0.0
        except (TypeError, ValueError):
            return 0.0

    notes = {}
    for r in closed_rows:
        sym = _rec_key(r)[0]
        if not sym:
            continue
        entry, out = _f(r.get("cmp_at_recommendation")), _f(r.get("outcome_price"))
        pnl = f" {(out - entry) / entry * 100:+.1f}%" if entry > 0 and out > 0 else ""
        word = _OUTCOME_WORDS.get(str(r.get("outcome_type", "")).upper(), "closed")
        odate = str(r.get("outcome_date", "") or "")[:10]
        notes[sym] = (f"Previous pick ({_rec_key(r)[1]}) closed in this run: {word}{pnl}"
                      + (f" on {odate}" if odate else "")
                      + " — today's levels; logged again on the next run if it still qualifies")
    by_sym = {}
    for s in (stocks or []):
        by_sym.setdefault(str(s.get("symbol", "") or "").strip(), []).append(s)
    if "alloc_rationale" not in df.columns:
        df["alloc_rationale"] = None
    done = set()
    for idx in df.index:
        sym = str(df.at[idx, "symbol"] or "").strip()
        note = notes.get(sym)
        if note is None:
            continue
        old = str(df.at[idx, "alloc_rationale"] or "").strip()
        new = note + (f" · {old}" if old and old not in ("—", "nan", "None") else "")
        df.at[idx, "alloc_rationale"] = new
        for s in by_sym.get(sym, []):
            s["alloc_rationale"] = new
        done.add(sym)
    return len(done)


def _set_run_status(status: str, detail: str = "") -> None:
    """v17.25.1: how this run ended, for the workflow (run_status.txt).
    OK (report mailed) · NOT_MAILED · CLOSED (weekend / holiday) ·
    NO_DATA (another machine may get it) · ERROR."""
    with open("run_status.txt", "w", encoding="utf-8") as fh:
        fh.write(f"{status}\n{detail}\n")


def _halt_run(reason: str, retry: bool) -> None:
    """v17.25.1: a run that stops before the analysis. While the workflow can still
    try another machine (RETRIES_LEFT), no mail: the next try reports."""
    print(f"🛑 Pipeline Halted: {reason}")
    _set_run_status("NO_DATA" if retry else "CLOSED", reason)
    if retry and int(os.getenv("RETRIES_LEFT") or 0) > 0:
        print("🔁 A new run on another machine starts now; no mail for this one.")
        return
    from reporting.email_service import send_analysis_email
    try:
        send_analysis_email(is_skip=True, skip_reason=reason, no_data=retry)
    except Exception as e:
        print(f"⚠️  Skip notification failed: {e}")


def run_master_pipeline():
    cleanup_temp_files()

    import sqlite3
    conn = sqlite3.connect("market_data.db")
    initialize_v7_tables(conn)          # data_bridge tables (daily_prices etc.)
    try:
        from backfill_history import init_all_tables as _init_bf
        _init_bf(conn)                  # backfill tables (fundamental_metrics,
    except Exception:                   # symbol_master, technical_indicators etc.)
        pass

    # v10.5: Defensive table init for older DBs that may be missing tables
    # added in later versions. init_all_tables uses CREATE TABLE IF NOT EXISTS
    # which is safe on existing DBs, but failure modes (partial creation,
    # interrupted runs) can leave holes. Explicitly ensure the tables we need.
    try:
        _c = conn.cursor()
        # Shareholding (QoQ deltas, Pledge Direction source)
        _c.execute("""
            CREATE TABLE IF NOT EXISTS shareholding (
                symbol        TEXT,
                date          TEXT,
                promoter_pct  REAL    DEFAULT 0,
                promoter_qoq  REAL    DEFAULT 0,
                pledge_pct    REAL    DEFAULT 0,
                pledge_dir    TEXT    DEFAULT '',
                fii_pct       REAL    DEFAULT 0,
                fii_qoq       REAL    DEFAULT 0,
                dii_pct       REAL    DEFAULT 0,
                dii_qoq       REAL    DEFAULT 0,
                public_float  REAL    DEFAULT 0,
                PRIMARY KEY (symbol, date)
            )
        """)
        # Fundamental metrics (forensic input columns — needed by v10.4 forensics engine)
        _c.execute("""
            CREATE TABLE IF NOT EXISTS fundamental_metrics (
                symbol TEXT, date TEXT,
                PRIMARY KEY (symbol, date)
            )
        """)
        # Add any missing forensic-input columns (ALTER is no-op if they exist)
        _existing = {r[1] for r in _c.execute("PRAGMA table_info(fundamental_metrics)").fetchall()}
        _forensic_cols = [
            ("ebit_cr",              "REAL DEFAULT 0"),
            ("int_expense_cr",       "REAL DEFAULT 0"),
            ("capex_cr",             "REAL DEFAULT 0"),
            ("total_assets_cr",      "REAL DEFAULT 0"),
            ("total_liab_cr",        "REAL DEFAULT 0"),
            ("retained_earnings_cr", "REAL DEFAULT 0"),
            ("working_cap_cr",       "REAL DEFAULT 0"),
            ("inventory_days",       "REAL DEFAULT 0"),
            ("receivable_days",      "REAL DEFAULT 0"),
            ("payable_days",         "REAL DEFAULT 0"),
            ("operating_cf_cr",      "REAL DEFAULT 0"),
            ("curr_assets_cr",       "REAL DEFAULT 0"),
            ("curr_liab_cr",         "REAL DEFAULT 0"),
            ("total_debt_cr",        "REAL DEFAULT 0"),
            ("cash_cr",              "REAL DEFAULT 0"),
            ("q_rev_cr",             "REAL DEFAULT 0"),
            ("q_pat_cr",             "REAL DEFAULT 0"),
            ("q_ebitda_cr",          "REAL DEFAULT 0"),
            ("q_end",                "TEXT"),            # v17.26
            ("ebitda_ttm_cr",        "REAL DEFAULT 0"),
            ("revenue_ttm_cr",       "REAL DEFAULT 0"),
        ]
        for _col, _typedef in _forensic_cols:
            if _col not in _existing:
                try:
                    _c.execute(f"ALTER TABLE fundamental_metrics ADD COLUMN {_col} {_typedef}")
                except Exception:
                    pass
        conn.commit()
        print("✅ v10.5: Defensive schema check passed — shareholding + forensic columns present")
    except Exception as _dex:
        print(f"⚠️  v10.5: Defensive init warning: {_dex}")

    conn.close()

    # ═══════════════════════════════════════════════════════════════════════════
    # SECTION 12B — GATE CHECK FIRST
    # Must pass ALL 6 conditions before ANY download, DB write, or analysis.
    # target_date = yesterday (next-morning schedule per master prompt v7)
    # ═══════════════════════════════════════════════════════════════════════════
    gate_result = gate_check()

    if not gate_result["run"]:
        _halt_run(gate_result["reason"], bool(gate_result.get("retry")))
        return

    # Gate passed — extract the target trading date.
    # NOTE: gate_result["bse_available"] is IGNORED — gate C4 tests a direct
    # URL that cloud/GitHub-Actions IPs cannot reach. BSE always runs via
    # the `bse` pip package which handles Akamai auth internally.
    target_date = gate_result["target_date"]   # datetime.date (yesterday)
    print(f"✅ Gate passed. Processing trading day: {target_date}")

    try:
        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1: MULTI-STREAM HARVESTING
        # ─────────────────────────────────────────────────────────────────────
        print("🚀 [Section 1] Harvesting Market Streams...")
        # Open BSE client once — reused for bhav, delivery, sme
        _get_bse_client()
        raw_nse   = download_nse_bhavcopy(target_date)
        raw_bse   = _bse_bhav(target_date)        # bse package — always attempted
        nse_deliv = download_nse_delivery(target_date)
        bse_deliv = _bse_delivery(target_date)    # bse package — always attempted
        sme_nse   = download_nse_sme_bhavcopy(target_date)
        sme_bse   = _bse_sme(target_date)         # best-effort
        fo_data   = download_nse_fo_participant_data(target_date)
        # Determine actual BSE availability for run_stats logging
        bse_available = isinstance(raw_bse, pd.DataFrame) and not raw_bse.empty
        print(f"   NSE: {'✅' if raw_nse is not None else '❌'}  "
              f"BSE: {'✅' if bse_available else '⚠️ NSE-only'}  "
              f"NSE-Deliv: {'✅' if nse_deliv is not None else '⚠️'}  "
              f"BSE-Deliv: {'✅' if bse_deliv is not None else '⚠️'}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 12B C5 — DATA INTEGRITY CHECK (post-download)
        # ─────────────────────────────────────────────────────────────────────
        integrity = check_data_integrity(raw_nse, raw_bse)
        if not integrity["pass"]:
            _halt_run(f"C5 FAIL: {integrity['message']}", True)
            return
        print(f"✅ C5 PASS: {integrity['message']}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 3J & 3K: SMART MONEY HARVEST
        # ─────────────────────────────────────────────────────────────────────
        print("🕵️  [Section 3J/K] Scraping Bulk Deals & Insider Trades...")
        bulk_deals_df   = pd.DataFrame()
        insider_trades_df = pd.DataFrame()
        try:
            from analysis.smart_money import SmartMoneyScraper
            scraper = SmartMoneyScraper()
            result_bulk = scraper.fetch_nse_bulk_deals()
            result_insider = scraper.fetch_sast_insider_trading()
            if result_bulk is not None:
                bulk_deals_df = result_bulk
            if result_insider is not None:
                insider_trades_df = result_insider
        except Exception as e:
            print(f"⚠️  Smart Money warning: {e}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1.1b (v17.22): ONE-TIME REPAIR OF STORED PRICE DATES
        # Before v17.22 each run's price rows were stamped with the runner's
        # UTC date, so runs that started after 00:00 UTC stored the bars one
        # day late. This re-dates the stored rows once (Yahoo closes of 10
        # liquid stocks decide each date's real trading day; unclear dates are
        # left alone; every change is logged in price_date_repair_log). Runs
        # BEFORE gap detection and the save, so both see true trading dates.
        # Until it has succeeded, today's rows keep the old stamp so the two
        # date conventions never mix (database/price_date_repair.py).
        # ─────────────────────────────────────────────────────────────────────
        _price_dates_ok = False
        try:
            from database.price_date_repair import run_price_date_repair
            _pdr = run_price_date_repair()
            _price_dates_ok = bool(_pdr.get("ok"))
            for _pdl in _pdr.get("log_lines", []):
                print(_pdl)
        except Exception as _pdre:
            print(f"   ⚠️  v17.22 price-date repair skipped (non-fatal, retry next run): "
                  f"{type(_pdre).__name__}: {_pdre}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1.2: GAP DETECTION — must run BEFORE save_to_database
        # Read MAX(date) now while the DB still reflects the last real run.
        # After save_to_database() the MAX date becomes target_date → gap = 0
        # (v17.22: rows are stored under the trading date).
        # v17.22.2: trading days come from the NSE holiday calendar
        # (missing_trading_days) and ONE missed day is enough to fill — before,
        # weekdays were counted and only a gap of 2+ was filled, so a single
        # skipped day (24-Nov-2026: the scheduled run stopped at the NSE file
        # check) was never downloaded. Only once the stored dates are repaired
        # (Section 1.1b): before that MAX(date) is a day late and a gap-filled
        # bar would carry the other date convention.
        # ─────────────────────────────────────────────────────────────────────
        _missed_trading_days = 0
        _gap_trading_days    = []
        if _price_dates_ok:
            try:
                import sqlite3 as _sq_gap
                from ingestion.trading_day_calendar import missing_trading_days
                _conn_gap  = _sq_gap.connect("market_data.db")
                _last_row  = _conn_gap.execute(
                    "SELECT MAX(date) FROM daily_prices WHERE exchange='NSE'"
                ).fetchone()
                _conn_gap.close()
                _last_ds = _last_row[0] if _last_row and _last_row[0] else None
                _gap_trading_days    = missing_trading_days(_last_ds, target_date)
                _missed_trading_days = len(_gap_trading_days)
                if _missed_trading_days >= GAP_FILL_MIN_DAYS:
                    print(f"⚠️  [Gap Detect] {_missed_trading_days} trading day(s) missing "
                          f"since {_last_ds}: "
                          f"{', '.join(str(_g) for _g in _gap_trading_days)}")
            except Exception as _gde:
                print(f"   ⚠️  Gap detection (non-critical): {_gde}")
        else:
            print("   ⚠️  Gap detection waits for the v17.22 price-date repair "
                  "(stored dates not yet on the trading-day convention)")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1.3: DATABASE SYNC
        # ─────────────────────────────────────────────────────────────────────
        # v17.22: rows are stored under the TRADING date, not the runner's
        # clock (UTC) — see save_to_database(). Only once the stored dates
        # have been repaired (Section 1.1b); until then the old stamp is kept.
        _trade_iso = target_date.strftime("%Y-%m-%d") if _price_dates_ok else None
        if not _price_dates_ok:
            print("   ⚠️  v17.22: price rows keep the runner-date stamp until the "
                  "price-date repair has run")
        save_to_database(
            nse_data=raw_nse, bse_data=raw_bse,
            nse_del=nse_deliv, bse_del=bse_deliv,
            sme_nse=sme_nse, sme_bse=sme_bse,
            participant_data=fo_data,
            trade_date=_trade_iso,
        )

        if not bulk_deals_df.empty:
            save_to_database(df=bulk_deals_df, table="bulk_deals", trade_date=_trade_iso)
        if not insider_trades_df.empty:
            save_to_database(df=insider_trades_df, table="insider_trades", trade_date=_trade_iso)

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1.4: GAP-FILL — backfill missing trading days
        # Runs after today's data is saved. Downloads missing days from
        # NSE archives so technicals (SMA, Chg% windows) and the outcome
        # tracker (which walks every bar after a pick) see every trading day.
        # v17.22.2: one missed trading day is enough (GAP_FILL_MIN_DAYS).
        # ─────────────────────────────────────────────────────────────────────
        _indicators_refreshed = False
        if _missed_trading_days >= GAP_FILL_MIN_DAYS:
            print(f"🔄 [Gap Fill] Downloading {_missed_trading_days} missing trading days...")
            try:
                from backfill_history import (
                    init_all_tables    as _bf_init,
                    download_nse_bhav  as _dl_nse,
                    download_bse_bhav  as _dl_bse,
                    normalise          as _norm,
                    upsert             as _upsert,
                    _compute_all_indicators,
                )
                import tempfile as _tmp, sqlite3 as _sq2
                from bse import BSE as _BseClient
                _bf_tmp  = _tmp.mkdtemp(prefix="gapfill_")
                _bf_conn = _sq2.connect("market_data.db")
                _bf_init(_bf_conn)
                try:
                    _bf_bse = _BseClient(download_folder=_bf_tmp)
                except Exception:
                    _bf_bse = None

                _filled = 0
                for _gd in _gap_trading_days:
                    _gd_iso  = _gd.strftime("%Y-%m-%d")
                    _nse_raw = _dl_nse(_gd)
                    _nse_df  = _norm(_nse_raw, "NSE") if _nse_raw is not None else None
                    if _nse_df is not None:
                        _nse_df["date"] = _gd_iso
                        _upsert(_nse_df, "daily_prices", _bf_conn)
                        _filled += 1
                    if _bf_bse:
                        try:
                            _bse_raw = _dl_bse(_gd, _bf_bse, _bf_tmp)
                            _bse_df  = _norm(_bse_raw, "BSE") if _bse_raw is not None else None
                            if _bse_df is not None:
                                _bse_df["date"] = _gd_iso
                                _upsert(_bse_df, "daily_prices", _bf_conn)
                        except Exception:
                            pass
                _bf_conn.commit()
                if _filled > 0:
                    print(f"   ✅ Gap filled: {_filled}/{_missed_trading_days} days. "
                          f"Recomputing indicators...")
                    _compute_all_indicators(_bf_conn)
                    _indicators_refreshed = True
                else:
                    print(f"   ⚠️  Gap fill: no NSE bhavcopy downloaded for "
                          f"{', '.join(str(_g) for _g in _gap_trading_days)} "
                          f"(archive older than ~30 days, or not a trading day). "
                          f"Continuing with available data.")
                _bf_conn.close()
                import shutil as _sh
                _sh.rmtree(_bf_tmp, ignore_errors=True)
            except Exception as _gfe:
                print(f"   ⚠️  Gap fill error (non-critical): {_gfe}")

        # ── Section 1.4b (v17.23): delivery % for stored days that lack it ────
        if _price_dates_ok:
            try:
                import sqlite3 as _sq_dl
                from database.delivery_history import refill_delivery
                _dl_conn = _sq_dl.connect("market_data.db")
                try:
                    refill_delivery(_dl_conn)
                finally:
                    _dl_conn.close()
            except Exception as _dhe:
                print(f"   ⚠️  Delivery history refill skipped (non-critical): {_dhe}")

        # ── Section 1.4c (v17.25): splits and bonuses ─────────────────────────
        # Restates the bars before an ex-date in the new share unit, so a 2:1
        # bonus is not read as a 67 % crash (database/corporate_actions.py).
        # Source: NSE's daily report bundle, every trading day read once.
        # After the save and the gap-fill, before the indicators.
        _ex_day_prev = {}      # ex-date today: previous close in the new share unit
        if _price_dates_ok:
            try:
                import sqlite3 as _sq_ca
                from ingestion.nse_daily_reports import refresh as _read_nse_reports
                from database.corporate_actions import run_corporate_actions
                _ca_conn = _sq_ca.connect("market_data.db")
                try:
                    _nr = _read_nse_reports(_ca_conn)
                    print(f"🗞️  NSE daily reports: {_nr['read']} day(s) read in {_nr['seconds']} s"
                          + (f" · {_nr['left']} left for the next run" if _nr["left"] else "")
                          + (f" · no answer for {len(_nr['failed'])}" if _nr["failed"] else ""))
                    _ca = run_corporate_actions(_ca_conn)
                finally:
                    _ca_conn.close()
                for _cal in _ca["lines"]:
                    print(_cal)
                _ex_day_prev = _ca["ex_day"]
                if _ca["applied"]:
                    _indicators_refreshed = False
            except Exception as _cae:
                print(f"   ⚠️  Splits / bonuses not checked in this run (non-critical): "
                      f"{type(_cae).__name__}: {_cae}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 1.5 (v12.7 #12 FIX): DAILY TECHNICAL RECOMPUTE
        # Pre-v12.7 the daily flow saved today's NSE+BSE prices to
        # daily_prices but never re-ran _compute_all_indicators unless
        # gap-fill triggered. Result: technical_indicators / weekly_momentum
        # stayed pinned to the last backfill date, so SMA200 / RSI / MACD
        # / R1/S1/R2/S2 / chg_2w/chg_4w in the Excel were one trading day
        # stale (and for dual-listed stocks, the values were also wrong
        # for separate reasons fixed in #1/#2/#5). After this refresh the
        # daily Excel uses today's prices in every rolling window.
        # Skipped only if gap-fill already ran the recompute above.
        # v17.22.2: keyed on whether the recompute actually ran — before, a
        # gap-fill that downloaded nothing (or failed) skipped BOTH recomputes
        # and left every technical one day stale.
        if not _indicators_refreshed:
            try:
                from backfill_history import _compute_all_indicators as _ci_daily
                import sqlite3 as _sq_daily
                _daily_conn = _sq_daily.connect("market_data.db")
                print("📊 [Section 1.5] Refreshing technicals with today's prices...")
                _ci_daily(_daily_conn)
                _daily_conn.close()
            except Exception as _rfe:
                print(f"   ⚠️  Daily technical refresh skipped (non-critical): {_rfe}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 0: PRE-SCREENING FUNNEL (STAGES 1–3)
        # ─────────────────────────────────────────────────────────────────────
        print("🔍 [Section 0] Executing Funnel Stages 1–3...")
        all_stocks = get_today_consolidated_data(
            target_date,
            nse_main=raw_nse, nse_sme=sme_nse,
            bse_main=raw_bse, bse_sme=sme_bse,
            nse_deliv=nse_deliv, bse_deliv=bse_deliv,
        )

        if all_stocks.empty:
            print("❌ Consolidation produced empty DataFrame. Aborting.")
            return

        # v17.25: on the ex-date of a split the bhavcopy's previous close is still in
        # the old unit; the circuit filter would drop the stock as "-67 %".
        if _ex_day_prev:
            _xd = all_stocks["symbol"].map(_ex_day_prev)
            all_stocks["prev_close"] = _xd.where(_xd.notna(), all_stocks["prev_close"])

        stage1_candidates = stage_1_filter(all_stocks.to_dict("records"))
        stage2_qualified  = stage_2_fundamental_scorer(pd.DataFrame(stage1_candidates))
        final_100_df      = get_top_candidates(stage2_qualified, run_date=target_date.strftime("%Y-%m-%d"))
        final_100_list    = final_100_df.to_dict("records")

        print(f"   Universe: {len(all_stocks)} → Stage1: {len(stage1_candidates)} "
              f"→ Stage2: {len(stage2_qualified)} → Stage3: {len(final_100_list)}")

        # ── v17.15: HELD-POSITION MONITORING ────────────────────────────────
        # Open positions usually rotate out of the daily top 100 within days.
        # Their AI cards were then built from the tracker row alone (entry, SL,
        # target), so the model saw "—" for every fundamental / technical /
        # valuation field and wrote "data is missing", and CMP was the ENTRY
        # price. Held symbols are now appended here so they pass through the
        # SAME enrichment, forensics, fair-value, scoring and news steps as the
        # top 100. They carry _held_monitor=True and are split out again before
        # Section 9/10, so the dashboard, Gold sheet and saved scores are
        # unchanged. Non-fatal: any error leaves the list exactly as it was.
        _held_monitor_syms = []
        try:
            from database.data_bridge import get_open_recommendations as _gor_hm
            _in_top = {str(x.get("symbol", "")).strip() for x in final_100_list}
            # v17.25: their only use is the AI card on the Performance sheet, so
            # positions picked before PERFORMANCE_SINCE (not shown there) need none.
            from analysis.performance_window import in_window as _in_window
            _want = [str(r.get("symbol", "")).strip() for r in (_gor_hm(gold_only=True) or [])
                     if _in_window(r.get("recommendation_date"))]
            for _x in final_100_list:
                _x["_open_pick"] = str(_x.get("symbol", "")).strip() in _want
            _want = [x for x in dict.fromkeys(_want) if x and x not in _in_top]
            if _want:
                _cols = list(final_100_df.columns)
                _num = set(final_100_df.select_dtypes("number").columns)
                _pools = []
                for _src in (stage2_qualified, pd.DataFrame(stage1_candidates), all_stocks):
                    try:
                        if isinstance(_src, pd.DataFrame) and not _src.empty and "symbol" in _src.columns:
                            _pools.append(_src)
                    except Exception:
                        pass
                for _sym in _want:
                    _row = None
                    for _src in _pools:
                        _hit = _src[_src["symbol"].astype(str).str.strip() == _sym]
                        if not _hit.empty:
                            _row = _hit.iloc[0].to_dict(); break
                    if _row is None:
                        continue          # not traded today — tracker stub is used later
                    for _c in _cols:      # same key set as a funnel row
                        if _c not in _row:
                            _row[_c] = 0 if _c in _num else ""
                    _row["_held_monitor"] = True
                    final_100_list.append(_row)
                    _held_monitor_syms.append(_sym)
            if _held_monitor_syms:
                print(f"   👁  Held positions added for full analysis (not among today's stocks): "
                      f"{', '.join(_held_monitor_syms)}")
        except Exception as _hme:
            print(f"   ⚠️  held-position monitoring skipped (non-fatal): {_hme}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 6: CORE ANALYTICAL ENGINES
        # ─────────────────────────────────────────────────────────────────────
        v7_engine   = V7AnalysisEngine()
        forensics   = ForensicsEngine()
        rotation    = SectorRotationRadar()
        formatter   = ReportFormatter()
        historical_map = get_historical_quarter_data(
            [s.get("symbol", "") for s in final_100_list]
        )

        # v12.8 (#14): pre-load yfinance 404 cache once so forensics fetch
        # skips recently-failed symbols. Saves ~5-8s per cached symbol.
        _yf_skip_set = set()
        try:
            import sqlite3 as _sq_yfc
            _yfc = _sq_yfc.connect("market_data.db")
            from datetime import datetime as _dt_yfc, timedelta as _td_yfc
            _cutoff = (_dt_yfc.now() - _td_yfc(days=30)).strftime("%Y-%m-%d")
            _yf_skip_set = {(r[0], r[1]) for r in _yfc.execute(
                "SELECT symbol, suffix FROM failed_yfinance_lookups WHERE failed_on >= ?",
                (_cutoff,)
            ).fetchall()}
            _yfc.close()
            if _yf_skip_set:
                print(f"   ℹ️  yfinance 404 cache: {len(_yf_skip_set)} (symbol, suffix) "
                      f"entries will be skipped this run")
        except Exception:
            pass

        for stock in final_100_list:
            sym = stock.get("symbol", "")
            h_data = historical_map.get(sym) or {}   # None-safe: key exists with None value

            # v17.24: holdings are not loaded yet here, so no change can be
            # computed. Section 5A.4 sets all four once they are.
            stock['promoter_qoq'] = stock['fii_qoq'] = stock['dii_qoq'] = "—"
            stock['pledge_dir'] = "—"

            # Section 2: Latest Intelligence
            stock["intel_queries"] = fetch_latest_intelligence(
                sym, stock.get("sector", "")
            )

            # Section 3J: Bulk Deal Sentiment
            if not bulk_deals_df.empty and "symbol" in bulk_deals_df.columns:
                deals = bulk_deals_df[bulk_deals_df["symbol"] == sym]
                buy_vol  = deals[deals.get("type", pd.Series()) == "BUY"]["quantity"].sum() if "type" in deals.columns else 0
                sell_vol = deals[deals.get("type", pd.Series()) == "SELL"]["quantity"].sum() if "type" in deals.columns else 0
                stock["net_inst_flow"]       = buy_vol - sell_vol
                stock["smart_money_sentiment"] = "ACCUMULATION" if stock["net_inst_flow"] > 0 else "NEUTRAL"
            else:
                stock["net_inst_flow"]       = 0
                stock["smart_money_sentiment"] = "NEUTRAL"

            # Section 3K: Insider Buying
            if not insider_trades_df.empty and "symbol" in insider_trades_df.columns:
                ins_buys = insider_trades_df[
                    (insider_trades_df["symbol"] == sym) &
                    (insider_trades_df.get("mode", pd.Series()) == "Market Purchase")
                ] if "mode" in insider_trades_df.columns else pd.DataFrame()
                stock["insider_buy_alert"] = "YES" if not ins_buys.empty else "NO"
            else:
                stock["insider_buy_alert"] = "NO"

            # Section 3A/3C: Valuation & Growth
            stock.update(v7_engine.apply_section_3A_valuation(stock))
            stock.update(v7_engine.apply_section_3C_growth(stock))

            # v10.4: Inline forensic-input fetch — pulls ticker.balance_sheet,
            # ticker.cashflow, ticker.income_stmt directly from yfinance for
            # THIS symbol (~2s per stock). Populates
            # the absolute ₹Cr values (ebit_cr, int_expense_cr, total_assets_cr,
            # retained_earnings_cr, working_cap_cr, capex_cr, inventory_days,
            # receivable_days, payable_days) that Altman Z / Beneish M / CCC /
            # Int Coverage need. Without this, those columns show '—'.
            try:
                _forensic_inputs = ForensicsEngine.fetch_forensic_inputs(sym, skip_set=_yf_skip_set)
                if _forensic_inputs:
                    # Merge but don't overwrite existing valid values
                    for _fk, _fv in _forensic_inputs.items():
                        if _fk not in stock or stock[_fk] in (None, "", "—", 0, 0.0):
                            stock[_fk] = _fv
            except Exception:
                pass   # never block pipeline on a single stock's fetch

            # Section 3B/3D/3G: Forensics
            stock.update(forensics.calculate_accounting_forensics(stock))

            # Section 3E: Capital Allocation
            roce = stock.get("roce", 0) or 0
            wacc = 11.5
            stock["wealth_creation_spread"] = roce - wacc
            stock["allocation_tag"] = "WEALTH CREATOR" if roce > wacc else "VALUE ERODER"

            # Section 3F: Ownership Trends
            hist = historical_map.get(sym)
            stock.update(analyze_ownership_trends(stock, hist))

            # Section 3H: Anti-Trigger Guard
            guard = v7_engine.apply_section_3H_guards(stock)
            stock["spike_suppressed"]  = guard["suppressed"]
            stock["guard_reasons"]     = ", ".join(guard["reasons"])
            # risk_flag_active is read by scoring_engine for -10 penalty.
            # Bridge from spike_suppressed (same condition, different key name).
            stock["risk_flag_active"]  = guard["suppressed"]

            # Section 3I: Early Entry Score deferred to Section 6 scoring loop
            # (vol_ratio, rsi, supertrend, 2w_chg are not available yet in this pass)
            stock.setdefault("early_entry_score", 0)
            stock.setdefault("early_mover_badge", "")
            stock.setdefault("early_label", "EMERGING")

            # Section 3L: Sector Rotation Stage — derived from technical signals
            # Uses RSI + MACD + Supertrend + 4w_chg (all reliably populated)
            _sec_ret  = _sf(stock.get("4w_chg", 0), 0)
            _2w_ret   = _sf(stock.get("2w_chg", 0), 0)
            _rsi_rs   = _sf(stock.get("rsi", 50), 50)
            _macd_rs  = str(stock.get("macd_signal", "NEUTRAL")).upper()
            _st_rs    = str(stock.get("supertrend", "NEUTRAL")).upper()
            _del_rs   = _sf(stock.get("delivery_pct", 0), 0)
            _vol_rs   = _sf(stock.get("vol_ratio", 1.0), 1.0)
            if _rsi_rs > 70 and _sec_ret > 5:
                _rot_stage = "STAGE 3 — MOMENTUM PEAK"
            elif _rsi_rs > 70 and "SELL" in _macd_rs:
                _rot_stage = "STAGE 4 — DISTRIBUTION"
            elif _sec_ret < -3 and _rsi_rs < 45:
                _rot_stage = "STAGE 4 — DISTRIBUTION"
            elif "BUY" in _st_rs and "BUY" in _macd_rs and _sec_ret > 2:
                _rot_stage = "STAGE 2 — CONFIRMED UPTREND"
            elif 40 < _rsi_rs <= 58 and "BUY" in _macd_rs and _2w_ret > _sec_ret:
                _rot_stage = "STAGE 1 — EARLY ACCUMULATION"
            elif _del_rs >= 65 and _vol_rs >= 1.8 and _rsi_rs < 60:
                _rot_stage = "STAGE 1 — EARLY ACCUMULATION"
            else:
                _rot_stage = "NEUTRAL"
            stock["rotation_stage"] = _rot_stage

            # Ensure selection_reason is present for all stocks
            if not stock.get("selection_reason"):
                cap = str(stock.get("cap_category","") or "")
                d   = float(stock.get("delivery_pct", 0) or 0)
                v   = float(stock.get("vol_ratio", 1.0) or 1.0)
                parts = []
                if "LARGE" in cap.upper(): parts.append("Large-cap institutional quality")
                elif "MID" in cap.upper(): parts.append("Mid-cap growth candidate")
                else: parts.append("Small/micro-cap high-growth candidate")
                if d >= 65: parts.append(f"strong institutional delivery {d:.0f}%")
                if v >= 2.0: parts.append(f"volume surge {v:.1f}× avg")
                stock["selection_reason"] = "; ".join(parts) or "Passed quality filters"

            # Section 4: Balance Sheet Health — fed with yfinance data
            from analysis.bs_engine import BalanceSheetEngine
            _debt_bs  = _sf(stock.get("total_debt", stock.get("total_debt_cr", 0)), 0)
            _cash_bs  = _sf(stock.get("cash", stock.get("cash_cr", 0)), 0)
            _de_bs    = _sf(stock.get("debt_equity", 0), 0)
            _cr_bs    = _sf(stock.get("current_ratio", 0), 0)
            _fcf_bs   = _sf(stock.get("fcf", stock.get("fcf_cr", 0)), 0)
            _roe_bs   = _sf(stock.get("roe", 0), 0)
            _pb_bs    = _sf(stock.get("pb", 0), 0)
            _cmp_bs   = _sf(stock.get("close", 0), 0)
            _nw_bs    = round(_cmp_bs / _pb_bs, 2) if _pb_bs > 0 and _cmp_bs > 0 else 1

            current_bs_dict = {
                "total_debt":             _debt_bs,
                "cash_equivalents":       _cash_bs,
                "networth":               max(_nw_bs, 1),
                "roe":                    _roe_bs,
                "dio": 0, "dso": 0, "cwip": 0, "net_block": 1,
                "goodwill": 0, "contingent_liabilities": 0,
                "st_borrowings":  _debt_bs * 0.4 if _de_bs > 1.5 else 0,
                "lt_borrowings":  _debt_bs * 0.6 if _debt_bs > 0 else 0,
                "cfo_pat_2q_low": _fcf_bs < 0,
            }
            hist_q = historical_map.get(sym) or {}
            bs_report = BalanceSheetEngine().analyze_bs_health(current_bs_dict, hist_q)

            # Add quick yfinance-driven flags
            _extra_flags = []
            if _de_bs > 2.0:       _extra_flags.append(f"HIGH D/E {round(_de_bs,1)}x")
            if 0 < _cr_bs < 1.0:   _extra_flags.append(f"LOW LIQUIDITY {round(_cr_bs,2)}")
            if _fcf_bs < 0:        _extra_flags.append("NEGATIVE FCF")
            if _debt_bs > 0 and _cash_bs > 0:
                _cov = _cash_bs / _debt_bs
                if _cov < 0.1:     _extra_flags.append(f"LOW CASH COVER {round(_cov,2)}x")

            _all_flags = bs_report.get("flags", []) + _extra_flags
            _status    = bs_report.get("status", "HEALTHY")
            if _extra_flags and _status == "HEALTHY": _status = "WATCH"

            _cover_s = f"{round(_cash_bs/_debt_bs,2)}x" if _debt_bs > 0 else "N/A"
            _de_s    = f"D/E {round(_de_bs,1)}x" if _de_bs > 0 else ""
            stock["bs_status"] = _status
            stock["bs_flags"]  = ", ".join(_all_flags) if _all_flags else "No red flags detected"
            stock["bs_output"] = (
                f"BS:{_status} | Cash ₹{int(_cash_bs)}Cr vs Debt ₹{int(_debt_bs)}Cr"
                f" | Cover {_cover_s} | FCF:{'↓' if _fcf_bs < 0 else '↑'}"
                + (f" | {_de_s}" if _de_s else "")
                + (f" | {', '.join(_all_flags)}" if _all_flags else " | No flags")
            )

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 4B: NSE FUNDAMENTALS REFRESH (before DB enrichment reads)
        # Fetch PE, EPS, sector, company_name, promoter%, FII%, DII%
        # for today's stocks (v17.27: up to 300, before 100)
        # Must run BEFORE Section 5 so DB is populated when we read it
        # ─────────────────────────────────────────────────────────────────────
        print("\n🏦 [Section 4B] Refreshing fundamentals of the selected stocks...")
        try:
            from backfill_history import fetch_nse_fundamentals, init_all_tables
            import sqlite3 as _sq_pre
            _conn_pre = _sq_pre.connect("market_data.db")
            init_all_tables(_conn_pre)   # ensures fundamental_metrics, symbol_master etc. exist

            # ── Seed symbol_master from daily_prices for today's symbols ────
            # fetch_nse_fundamentals uses UPDATE (not INSERT), so rows must exist first.
            # Seed from MAX(date): before v17.22 save_to_database stamped rows
            # with the runner's date, not target_date; since v17.22 (after the
            # one-time price-date repair) rows carry target_date. MAX(date) is
            # today's rows either way.
            try:
                _conn_pre.execute("""
                    INSERT OR IGNORE INTO symbol_master (symbol, isin, exchange, updated_on)
                    SELECT DISTINCT symbol, isin, exchange, date
                    FROM daily_prices
                    WHERE date = (SELECT MAX(date) FROM daily_prices)
                    AND symbol != ''
                """)
                _conn_pre.commit()
                _seeded = _conn_pre.execute(
                    "SELECT COUNT(*) FROM symbol_master").fetchone()[0]
                print(f"   ✅ symbol_master seeded: {_seeded} symbols")
            except Exception as _se:
                print(f"   ⚠️  symbol_master seed: {_se}")

            _nse_syms = [s.get("symbol","") for s in final_100_list
                        if s.get("exchange_tag","") not in ("BSE_SME","BSE_ONLY")
                        and s.get("symbol","")]
            fetch_nse_fundamentals(_conn_pre, _nse_syms, max_symbols=len(_nse_syms))
            _conn_pre.close()
            print(f"   ✅ NSE fundamentals refreshed for {len(_nse_syms)} stocks")
        except Exception as _epre:
            print(f"   ⚠️  NSE fundamentals refresh: {_epre}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5: WEEKLY MOMENTUM DELTAS + DB ENRICHMENT
        # Pull 52w high/low, day_chg, technical indicators, company_name
        # from tables already populated by backfill_history.py + Section 4B
        # ─────────────────────────────────────────────────────────────────────
        print("📈 [Section 5] Calculating Weekly Momentum + DB Enrichment...")
        import sqlite3 as _sq
        _db = "market_data.db"
        _date_str = target_date.strftime("%Y-%m-%d")
        # Ensure new DB columns exist (idempotent — safe to run every time)
        try:
            import sqlite3 as _sq_mig
            _mc = _sq_mig.connect(_db)
            _existing_cols = {r[1] for r in _mc.execute(
                "PRAGMA table_info(fundamental_metrics)").fetchall()}
            for _col, _typedef in [
                ("operating_cf_cr","REAL DEFAULT 0"),
                ("curr_assets_cr", "REAL DEFAULT 0"),
                ("curr_liab_cr",   "REAL DEFAULT 0"),
                ("div_yield",      "REAL DEFAULT 0"),
                ("payout_ratio",   "REAL DEFAULT 0"),
                ("rev_yoy",        "REAL DEFAULT 0"),
                ("pat_yoy",        "REAL DEFAULT 0"),
                ("npm_q1",           "REAL DEFAULT 0"),
                ("npm_q2",           "REAL DEFAULT 0"),
                ("npm_q3",           "REAL DEFAULT 0"),
                ("margin_expansion", "INTEGER DEFAULT 0"),
                ("q_rev_cr",         "REAL DEFAULT 0"),
                ("q_pat_cr",         "REAL DEFAULT 0"),
                ("q_ebitda_cr",      "REAL DEFAULT 0"),
                ("q_end",            "TEXT"),
                ("ebitda_ttm_cr",    "REAL DEFAULT 0"),
                ("revenue_ttm_cr",   "REAL DEFAULT 0"),
                ("ebitda_cagr_1y",   "REAL DEFAULT 0"),
                ("rev_cagr_1y",      "REAL DEFAULT 0"),
                ("rev_cagr_3y",      "REAL DEFAULT 0"),
                ("pat_cagr_1y",      "REAL DEFAULT 0"),
                ("pat_cagr_3y",      "REAL DEFAULT 0"),
                # ── v10.2 FORENSIC INPUTS ────────────────────────────────────
                ("ebit_cr",              "REAL DEFAULT 0"),
                ("int_expense_cr",       "REAL DEFAULT 0"),
                ("capex_cr",             "REAL DEFAULT 0"),
                ("total_assets_cr",      "REAL DEFAULT 0"),
                ("total_liab_cr",        "REAL DEFAULT 0"),
                ("retained_earnings_cr", "REAL DEFAULT 0"),
                ("working_cap_cr",       "REAL DEFAULT 0"),
                ("inventory_days",       "REAL DEFAULT 0"),
                ("receivable_days",      "REAL DEFAULT 0"),
                ("payable_days",         "REAL DEFAULT 0"),
            ]:
                if _col not in _existing_cols:
                    _mc.execute(
                        f"ALTER TABLE fundamental_metrics ADD COLUMN {_col} {_typedef}")
            _mc.commit(); _mc.close()
        except Exception:
            pass

        # Bulk-load technical indicators for all 100 symbols in one query
        _syms = [s.get("symbol","") for s in final_100_list]
        _sym_placeholders = ",".join(["?"]*len(_syms))
        _ti_map = {}
        _share_f = {}
        _sm_map = {}   # symbol_master: company_name, sector, cap_category
        _dp_map = {}   # daily_prices extra cols: day_chg_pct, 52w high/low
        try:
            _conn = _sq.connect(_db)
            # Fundamental metrics (latest per symbol)
            _fm_map = {}
            try:
                _fm_rows = _conn.execute(
                    f"""SELECT fm.symbol,
                        fm.pe_ttm, fm.pb, fm.earn_yield,
                        COALESCE(fm.div_yield, 0)      as div_yield,
                        0 as piotroski_f, 0 as altman_z, 0 as beneish_m,
                        fm.roe, fm.roce, fm.roa,
                        fm.gross_margin, fm.ebitda_margin, fm.net_margin,
                        fm.de_ratio, fm.current_ratio,
                        COALESCE(fm.rev_cagr_1y, 0)   as rev_cagr_1y,
                        COALESCE(fm.rev_cagr_3y, 0)   as rev_cagr_3y,
                        COALESCE(fm.pat_cagr_1y, 0)   as pat_cagr_1y,
                        COALESCE(fm.pat_cagr_3y, 0)   as pat_cagr_3y,
                        fm.total_debt_cr, fm.fcf_cr,
                        fm.nd_ebitda, fm.int_coverage,
                        fm.ps, fm.ev_ebitda, fm.peg,
                        fm.quick_ratio, fm.cash_cr, fm.fcf_yield,
                        COALESCE(fm.rev_yoy, 0)        as rev_yoy,
                        COALESCE(fm.pat_yoy, 0)        as pat_yoy,
                        COALESCE(fm.payout_ratio, 0)   as payout_ratio,
                        COALESCE(fm.npm_q1, 0)         as npm_q1,
                        COALESCE(fm.npm_q2, 0)         as npm_q2,
                        COALESCE(fm.npm_q3, 0)         as npm_q3,
                        COALESCE(fm.margin_expansion,0) as margin_expansion,
                        COALESCE(fm.q_rev_cr, 0)       as q_rev_cr,
                        COALESCE(fm.q_pat_cr, 0)       as q_pat_cr,
                        COALESCE(fm.q_ebitda_cr, 0)    as q_ebitda_cr,
                        COALESCE(fm.ebitda_cagr_1y, 0) as ebitda_cagr_1y
                        FROM fundamental_metrics fm
                        INNER JOIN (
                            SELECT symbol, MAX(date) as md FROM fundamental_metrics
                            WHERE symbol IN ({_sym_placeholders}) GROUP BY symbol
                        ) lt ON fm.symbol=lt.symbol AND fm.date=lt.md""",
                    _syms
                ).fetchall()
                for r in _fm_rows:
                    _fm_map[r[0]] = r[1:]
            except Exception:
                pass

            # Optional extended columns — separate query so a missing DB column
            # never breaks the main SELECT above (safe, degrades gracefully)
            _fm_ext = {}   # symbol → 13-tuple of forensic-input columns (v10.2)
            try:
                _ext_rows = _conn.execute(
                    f"""SELECT fm.symbol,
                        COALESCE(fm.operating_cf_cr,      0),
                        COALESCE(fm.curr_assets_cr,       0),
                        COALESCE(fm.curr_liab_cr,         0),
                        COALESCE(fm.ebit_cr,              0),
                        COALESCE(fm.int_expense_cr,       0),
                        COALESCE(fm.capex_cr,             0),
                        COALESCE(fm.total_assets_cr,      0),
                        COALESCE(fm.total_liab_cr,        0),
                        COALESCE(fm.retained_earnings_cr, 0),
                        COALESCE(fm.working_cap_cr,       0),
                        COALESCE(fm.inventory_days,       0),
                        COALESCE(fm.receivable_days,      0),
                        COALESCE(fm.payable_days,         0),
                        COALESCE(fm.ebitda_ttm_cr,        0),
                        COALESCE(fm.revenue_ttm_cr,       0),
                        COALESCE(fm.q_end,               ''), fm.date
                        FROM fundamental_metrics fm
                        INNER JOIN (
                            SELECT symbol, MAX(date) as md FROM fundamental_metrics
                            WHERE symbol IN ({_sym_placeholders}) GROUP BY symbol
                        ) lt ON fm.symbol=lt.symbol AND fm.date=lt.md""",
                    _syms
                ).fetchall()
                for r in _ext_rows:
                    _fm_ext[r[0]] = r[1:]
            except Exception:
                pass   # DB columns don't exist yet — will populate after next backfill

            # Shareholding (latest per symbol)
            _sh_map = {}
            try:
                _sh_rows = _conn.execute(
                    f"""SELECT sh.symbol, sh.promoter_pct, sh.promoter_qoq,
                        sh.pledge_pct, sh.pledge_dir, sh.fii_pct, sh.fii_qoq,
                        sh.dii_pct, sh.dii_qoq, sh.public_float
                        FROM shareholding sh
                        INNER JOIN (
                            SELECT symbol, MAX(date) as md FROM shareholding
                            WHERE symbol IN ({_sym_placeholders}) GROUP BY symbol
                        ) lt ON sh.symbol=lt.symbol AND sh.date=lt.md""",
                    _syms
                ).fetchall()
                for r in _sh_rows:
                    _sh_map[r[0]] = r[1:]
            except Exception:
                pass

            # Technical indicators (latest date per symbol)
            # v14.7: also pull 252-day avg ATR as baseline for regime detection.
            # v15.0 update: window extended from 60 days → 252 days (1 trading
            # year) to use the full 400-day price retention.
            # v15.0.1: SQLite's date(X, '-N days') subtracts CALENDAR days;
            #          '-252 days' captured only ~180 trading days. Widened
            #          to 365 cal ≈ 252 trading days.
            # v15.3 Phase 1: NSE trading-day calendar — compute EXACT 252-
            # trading-day cutoff via market_holidays table. Falls back to
            # 365-cal-day approximation if calendar empty (first run).
            try:
                from ingestion.trading_day_calendar import trading_day_window_iso
                _baseline_cutoff = trading_day_window_iso(_date_str, 252, "NSE")
                _baseline_filter_sql = "t2.date >= ?"
                _baseline_filter_arg = [_baseline_cutoff]
            except Exception:
                _baseline_cutoff = None
                _baseline_filter_sql = "t2.date >= date(t.date, '-365 days')"
                _baseline_filter_arg = []
            # Build the SQL — note correlated subquery needs different binding
            if _baseline_cutoff:
                _ti_rows = _conn.execute(
                    f"""SELECT t.symbol, t.sma_200, t.supertrend, t.adx, t.rsi_14,
                        t.macd_signal_txt, t.stoch_k, t.mfi_14, t.obv_signal,
                        t.above_vwap, t.support1, t.support2, t.resist1, t.resist2,
                        t.atr_14,
                        (SELECT AVG(t2.atr_14) FROM technical_indicators t2
                         WHERE t2.symbol = t.symbol
                           AND t2.date >= ?
                           AND t2.atr_14 > 0) AS atr_baseline_252d
                        FROM technical_indicators t
                        INNER JOIN (
                            SELECT symbol, MAX(date) as md FROM technical_indicators
                            WHERE symbol IN ({_sym_placeholders}) GROUP BY symbol
                        ) latest ON t.symbol=latest.symbol AND t.date=latest.md""",
                    [_baseline_cutoff] + _syms
                ).fetchall()
            else:
                _ti_rows = _conn.execute(
                    f"""SELECT t.symbol, t.sma_200, t.supertrend, t.adx, t.rsi_14,
                        t.macd_signal_txt, t.stoch_k, t.mfi_14, t.obv_signal,
                        t.above_vwap, t.support1, t.support2, t.resist1, t.resist2,
                        t.atr_14,
                        (SELECT AVG(t2.atr_14) FROM technical_indicators t2
                         WHERE t2.symbol = t.symbol
                           AND t2.date >= date(t.date, '-365 days')
                           AND t2.atr_14 > 0) AS atr_baseline_252d
                        FROM technical_indicators t
                        INNER JOIN (
                            SELECT symbol, MAX(date) as md FROM technical_indicators
                            WHERE symbol IN ({_sym_placeholders}) GROUP BY symbol
                        ) latest ON t.symbol=latest.symbol AND t.date=latest.md""",
                    _syms
                ).fetchall()
            for r in _ti_rows:
                _ti_map[r[0]] = r[1:]

            # Symbol master: company_name, sector, cap_category, updated_on(eps/mcap tag)
            _sm_rows = _conn.execute(
                f"SELECT symbol, company_name, sector, cap_category, updated_on FROM symbol_master "
                f"WHERE symbol IN ({_sym_placeholders})", _syms
            ).fetchall()
            for r in _sm_rows:
                _sm_map[r[0]] = r[1:]

            # 52w high/low and vol50d from full price history
            # v15.0.1: vol_50 widened to '-70 days' to capture ~50 trading days
            # 52w high/low correctly use '-365 days' = 1 calendar year, the
            # industry definition of "52-week".
            # v15.3 Phase 1: vol_50 uses EXACT 50 trading-day cutoff via
            # NSE calendar; falls back to 70-cal-day approximation.
            try:
                from ingestion.trading_day_calendar import trading_day_window_iso
                _vol50_cutoff = trading_day_window_iso(_date_str, 50, "NSE")
            except Exception:
                _vol50_cutoff = None

            try:
                if _vol50_cutoff:
                    _dp_rows = _conn.execute(
                        f"""SELECT dp.symbol,
                            MAX(CASE WHEN dp.date >= date(?, '-365 days') THEN dp.high  ELSE NULL END),
                            MIN(CASE WHEN dp.date >= date(?, '-365 days') THEN dp.low   ELSE NULL END),
                            AVG(CASE WHEN dp.date >= ? THEN dp.volume ELSE NULL END)
                            FROM daily_prices dp
                            WHERE dp.symbol IN ({_sym_placeholders}) AND dp.exchange='NSE'
                            GROUP BY dp.symbol""",
                        [_date_str, _date_str, _vol50_cutoff] + _syms
                    ).fetchall()
                else:
                    _dp_rows = _conn.execute(
                        f"""SELECT dp.symbol,
                            MAX(CASE WHEN dp.date >= date(?, '-365 days') THEN dp.high  ELSE NULL END),
                            MIN(CASE WHEN dp.date >= date(?, '-365 days') THEN dp.low   ELSE NULL END),
                            AVG(CASE WHEN dp.date >= date(?, '-70 days')  THEN dp.volume ELSE NULL END)
                            FROM daily_prices dp
                            WHERE dp.symbol IN ({_sym_placeholders}) AND dp.exchange='NSE'
                            GROUP BY dp.symbol""",
                        [_date_str, _date_str, _date_str] + _syms
                    ).fetchall()
                for r in _dp_rows:
                    _dp_map[r[0]] = r[1:]
            except Exception:
                pass

            # v17.26.1: Yahoo's P/B (and sometimes P/E) after a split or bonus
            try:
                from database.corporate_actions import share_factors
                _share_f = share_factors(_conn, (target_date - datetime.timedelta(days=_fig.SPLIT_LOOKBACK)).strftime("%Y-%m-%d"))
            except Exception as _sfe:
                print(f"   ⚠️  Splits of the last year not read: {_sfe}")

            _conn.close()
        except Exception as _e:
            print(f"⚠️  DB enrichment warning: {_e}")

        for stock in final_100_list:
            sym = stock.get("symbol", "")
            history = get_symbol_history(sym)

            # Weekly momentum from price history
            if not history.empty:
                # v17.26.1: "—" when the stock has not traded that long (it was 0)
                _closes = history["close"].tolist()
                def _chg(n):
                    return _fig.change_pct(_closes, n)
                stock["2w_chg"] = _chg(11)
                stock["4w_chg"] = _chg(21)
                stock["6w_chg"] = _chg(31)
                stock["8w_chg"] = _chg(41)
                # v17.0 Fix 2: 3-day ROC for momentum confirmation gate
                # _chg(4) = close[-1] vs close[-4] = 3 trading-day return
                stock["3d_roc"] = _chg(4)
            else:
                for k in ["2w_chg", "4w_chg", "6w_chg", "8w_chg", "3d_roc"]:
                    stock[k] = "—"

            # v17.23: regression beta (analysis/market_beta.py). No volatility
            # stand-in: unknown stays "—" and every consumer reads it as 1.0.
            if not stock.get("beta") or stock.get("beta") == "—":
                _beta_v = None
                try:
                    import sqlite3 as _sq2
                    from analysis.market_beta import stored_beta
                    _bc = _sq2.connect("market_data.db")
                    try:
                        _beta_v = stored_beta(_bc, sym)
                    finally:
                        _bc.close()
                except Exception as _bte:
                    print(f"   ⚠️  beta not read for {sym}: {_bte}")
                stock["beta"] = _beta_v if _beta_v is not None else "—"

            # v17.26.2: Yahoo's price at the fetch → the close of this trading day
            _px_k, _px_day, _eps_at = 1.0, "", 0.0
            # Enrich from symbol_master (+ parse EPS/mcap from updated_on tag)
            if sym in _sm_map:
                _sm_vals = _sm_map[sym]
                cn  = _sm_vals[0] if len(_sm_vals) > 0 else ""
                sec = _sm_vals[1] if len(_sm_vals) > 1 else ""
                cap = _sm_vals[2] if len(_sm_vals) > 2 else ""
                upd = _sm_vals[3] if len(_sm_vals) > 3 else ""
                if not stock.get("company_name") and cn:
                    stock["company_name"] = cn
                if not stock.get("sector") or stock.get("sector") == "General":
                    if sec:
                        stock["sector"] = sec
                if not stock.get("cap_category") or stock.get("cap_category") == "—":
                    if cap:
                        stock["cap_category"] = cap
                # Parse EPS and mcap from the tag in updated_on.
                # v15.8.1 fix: this block lives INSIDE `if sym in _sm_map:`
                # (where `upd` is defined). The v15.8 ETF-filter insertion
                # accidentally orphaned this block, making it dead code under
                # an unreachable branch — which dropped EPS/mcap/PE silently
                # for ALL stocks and caused Score/Storm/Spike/Altman to fall
                # systematically. Restored to original location.
                # Session 23 fix preserved: regex matches negative values for
                # loss-making stocks (P/E and EPS can both be negative).
                if upd and "|eps=" in str(upd):
                    import re as _re
                    _eps_m  = _re.search(r"eps=(-?[0-9.]+)", str(upd))
                    _mcap_m = _re.search(r"mcap=([0-9.]+)",  str(upd))
                    _pe_m   = _re.search(r"pe=(-?[0-9.]+)",  str(upd))
                    _px_m   = _re.search(r"px=([0-9.]+)",    str(upd))
                    _px_day, _eps_at = str(upd)[:10], float(_eps_m.group(1)) if _eps_m else 0.0
                    _px_k = _fig.price_factor(
                        stock.get("close"), _px_m and _px_m.group(1), _pe_m and _pe_m.group(1), _eps_at,
                        _px_day, target_date.strftime("%Y-%m-%d"))
                    if _px_k is None:
                        print(f"   🔧 {sym}: Yahoo's price {_px_m.group(1)} and the close {stock.get('close')} are not in the same "
                              "share unit (split) — P/E, P/B and fair value left out in this run")
                        _eps_m = _mcap_m = _pe_m = None
                    if _eps_m  and not stock.get("eps"):
                        stock["eps"]     = float(_eps_m.group(1))
                    if _mcap_m and not stock.get("mcap_cr"):
                        stock["mcap_cr"] = float(_mcap_m.group(1)) * _px_k     # at the close (v17.26.2)
                    if _pe_m   and not stock.get("pe"):
                        _pe_sm = float(_pe_m.group(1))
                        if abs(_pe_sm) < 500:                    # 500 = held at the cap
                            _pe_sm = round(_pe_sm * _px_k, 4)    # at the close (v17.26.2)
                        if abs(_pe_sm) < 500:
                            stock["pe"]  = _pe_sm
                        else:
                            # v17.21: same display rule as every other P/E
                            # path (v10.16): a value at the 500 clamp means
                            # "not meaningful" → "—" (LOTUSEYE showed 500 on
                            # 19-Oct-2026). The raw value is kept as pe_num so
                            # scoring is unchanged (≥ 500 is scored neutral).
                            stock["pe"]  = "—"
                            stock.setdefault("pe_num", _pe_sm)

            # ────────────────────────────────────────────────────────────
            # v15.8: POST-ENRICHMENT ETF/MF FILTER (second-pass)
            # ────────────────────────────────────────────────────────────
            # NSE bhavcopy does NOT include descriptive company names — only
            # tickers. The v15.2 name-marker filter in pre_screener.py runs
            # BEFORE enrichment, when `company_name` is still empty → markers
            # like " ETF" / "MUTUAL FUND" never match → ETFs leak through.
            #
            # The 13 May 2026 production run leaked 12 ETFs through this gap.
            # Solution: re-check markers now that company_name is loaded from
            # symbol_master. Two-stage filter with AMC-parent carve-out.
            #
            #   Stage 1: HARD-BLOCK markers (' ETF', 'MUTUAL FUND', 'BEES',
            #            etc.) — any match → BLOCK immediately.
            #
            #   Stage 2: SOFT-AMC markers ('ASSET MANAGEMENT', 'ASSET MGMT').
            #            ALLOW if name ENDS with AMC-parent suffix:
            #              'ASSET MANAGEMENT COMPANY LIMITED' / '...LTD'
            #              'ASSET MANAGEMENT LIMITED'         / '...LTD'
            #              'AMC LIMITED'                      / 'AMC LTD'
            #            BLOCK otherwise.
            #
            # AMC PARENT COMPANIES preserved (real operating businesses):
            #   HDFCAMC, NAM-INDIA, UTIAMC, ABSLAMC
            #
            # HSBC EDGE CASE: name has BOTH 'Asset Management' AND ' ETF' —
            # Stage 1 hard-block fires before Stage 2 carve-out evaluates,
            # so still correctly blocked.
            _cn_check = str(stock.get("company_name", "") or "").upper().strip().rstrip(".")
            _hard_block_markers = (
                " ETF",            # leading space prevents matching "PETF"
                "ETF -",           # "Edelweiss ETF - Nifty 50"
                "ETF \u2013",      # em-dash variant
                "MUTUAL FUND",
                "INDEX FUND",
                "FUND OF FUND",
                "BEES",            # NIFTYBEES, GOLDBEES, BANKBEES, etc.
                "G-SEC ETF",
                "BOND ETF", "LIQUID ETF",
                "GOLD ETF", "SILVER ETF", "BANK ETF",
                "NIFTY 50 ETF", "SENSEX ETF",
                "HOSPITALS ETF", "TECH ETF",
                "NIFTY50 VALUE",   # HDFCVALUE pattern
                "HANG SENG",       # Mirae Asset Hang Seng TECH
            )
            _hit_marker = None
            for _m in _hard_block_markers:
                if _m in _cn_check:
                    _hit_marker = _m
                    break

            if _hit_marker is None:
                # Stage 2: soft AMC markers WITH parent carve-out
                _soft_amc = ("ASSET MANAGEMENT", "ASSET MGMT")
                _soft_matched = any(m in _cn_check for m in _soft_amc)
                if _soft_matched:
                    _amc_parent_suffixes = (
                        "ASSET MANAGEMENT COMPANY LIMITED",
                        "ASSET MANAGEMENT COMPANY LTD",
                        "ASSET MANAGEMENT LIMITED",
                        "ASSET MANAGEMENT LTD",
                        "AMC LIMITED",
                        "AMC LTD",
                    )
                    if not any(_cn_check.endswith(s) for s in _amc_parent_suffixes):
                        _hit_marker = "ASSET MANAGEMENT (no parent-co suffix)"

            # v17.24: a company ISIN (INE…) outranks any word in the name.
            if _hit_marker and instrument_type(stock.get("isin")) == COMPANY:
                _hit_marker = None

            if _hit_marker:
                stock["_v158_etf_filtered"] = True
                stock["verdict"] = "FILTERED_ETF"
                stock["composite_score"] = 0
                stock["early_entry_score"] = 0
                continue   # skip the rest of enrichment for this ETF/MF
            # ────────────────────────────────────────────────────────────

            # cap_category from mcap (always computable from market cap thresholds)
            if not stock.get("cap_category") or stock.get("cap_category") == "—":
                _mcap = _sf(stock.get("mcap_cr", stock.get("mcap", 0)))
                if _mcap <= 0:
                    # Estimate mcap from close × approx shares (not perfect but better than blank)
                    _mcap = _sf(stock.get("close", 0), 0) * _sf(stock.get("volume", 0), 0) / 1e7
                if   _mcap >= 20000: stock["cap_category"] = "LARGE CAP"
                elif _mcap >=  5000: stock["cap_category"] = "MID CAP"
                elif _mcap >=   500: stock["cap_category"] = "SMALL CAP"
                elif _mcap >      0: stock["cap_category"] = "MICRO CAP"
                else:                stock["cap_category"] = "—"

            # day_change directly from close/prev_close in stock dict (always available)
            _cv  = _sf(stock.get("close", 0), 0)
            _pcv = _sf(stock.get("prev_close", 0), 0)
            if _cv > 0 and _pcv > 0:
                stock["day_change"] = round((_cv - _pcv) / _pcv * 100, 2)

            # 52w high/low and vol50 from DB history
            if sym in _dp_map:
                h52, l52, vol50 = _dp_map[sym]
                if h52 and float(h52) > 0: stock["high_52w"] = round(float(h52), 2)
                if l52 and float(l52) > 0: stock["low_52w"]  = round(float(l52), 2)
                if vol50 and float(vol50) > 0:
                    _curr_vol = _sf(stock.get("volume", 0), 0)
                    stock["vol_ratio"] = round(_curr_vol / float(vol50), 2)

            # Enrich from fundamental_metrics
            if sym in _fm_map:
                _fmv = list(_fm_map[sym]) + [0]*45
                # Cols 0-28 (original): pe,pb,ey,dy,pf,az,bm,roe,roce,roa,gm,em,nm,
                #       de,cr,rc1,rc3,pc1,pc3,td,fcf,nde,ic,ps,ev,peg,qr,cash,fcfy
                # Cols 29-31: rev_yoy, pat_yoy, payout_ratio
                # Cols 32-39: npm_q1, npm_q2, npm_q3, margin_expansion,
                #             q_rev_cr, q_pat_cr, q_ebitda_cr, ebitda_cagr_1y
                pe,pb,ey,dy,pf,az,bm,roe,roce,roa,gm,em,nm,de,cr,rc1,rc3,pc1,pc3,td,fcf,nde,ic,ps_v,ev_v,peg_v,qr_v,cash_v,fcfy_v = _fmv[:29] + [0]*(29-min(len(_fmv),29))
                rev_yoy_v    = _fmv[29] if len(_fmv) > 29 else 0
                pat_yoy_v    = _fmv[30] if len(_fmv) > 30 else 0
                payout_v     = _fmv[31] if len(_fmv) > 31 else 0
                # Quarterly / CAGR fields (cols 32-39 from extended SELECT)
                npm_q1_v     = _fmv[32] if len(_fmv) > 32 else 0
                npm_q2_v     = _fmv[33] if len(_fmv) > 33 else 0
                npm_q3_v     = _fmv[34] if len(_fmv) > 34 else 0
                mexp_v       = _fmv[35] if len(_fmv) > 35 else 0   # INTEGER 0/1
                q_rev_v      = _fmv[36] if len(_fmv) > 36 else 0
                q_pat_v      = _fmv[37] if len(_fmv) > 37 else 0
                q_ebitda_v   = _fmv[38] if len(_fmv) > 38 else 0
                ebitda_c1_v  = _fmv[39] if len(_fmv) > 39 else 0
                # ── v10.2 bridge: publish main-SELECT fields to forensic-engine keys ──
                # These go on the stock dict BEFORE forensics.calculate_accounting_forensics()
                # runs (which it does on line ~508, earlier in the pipeline). Since this
                # enrichment block runs in its own loop over final_100_list AFTER the
                # forensics call, we need to ALSO expose them for any downstream readers
                # (scoring, excel columns). Forensics engine accepts both _cr and non-_cr
                # names, so having total_debt_cr here is sufficient.
                try:
                    _td_n = float(td) if td not in (None, "", "—") else 0
                    if _td_n > 0: stock["total_debt_cr"] = _td_n
                except (ValueError, TypeError): pass
                try:
                    _cash_n = float(cash_v) if cash_v not in (None, "", "—") else 0
                    if _cash_n > 0: stock["cash_cr"] = _cash_n
                except (ValueError, TypeError): pass
                try:
                    _qr_n = float(q_rev_v) if q_rev_v not in (None, "", "—") else 0
                    if _qr_n > 0: stock["q_rev_cr"] = _qr_n
                except (ValueError, TypeError): pass
                try:
                    _qp_n = float(q_pat_v) if q_pat_v not in (None, "", "—") else 0
                    if _qp_n != 0: stock["q_pat_cr"] = _qp_n
                except (ValueError, TypeError): pass
                try:
                    _qe_n = float(q_ebitda_v) if q_ebitda_v not in (None, "", "—") else 0
                    if _qe_n > 0: stock["q_ebitda_cr"] = _qe_n
                except (ValueError, TypeError): pass
                # Extended fields from secondary safe query (0 if DB column missing)
                # v10.2: tuple now has 13 columns (forensic-engine inputs added)
                _ext = _fm_ext.get(sym, (0,)*16)
                if len(_ext) < 13:
                    _ext = tuple(list(_ext) + [0]*(16-len(_ext)))
                op_cf_v     = float(_ext[0])  if _ext[0]  else 0   # operating cash flow ₹Cr
                curr_ass_v  = float(_ext[1])  if _ext[1]  else 0   # current assets ₹Cr
                curr_liab_v = float(_ext[2])  if _ext[2]  else 0   # current liabilities ₹Cr
                _ebit_v     = float(_ext[3])  if _ext[3]  else 0   # EBIT ₹Cr
                _intx_v     = float(_ext[4])  if _ext[4]  else 0   # Interest expense ₹Cr
                _capex_v    = float(_ext[5])  if _ext[5]  else 0   # Capex ₹Cr
                _ta_v       = float(_ext[6])  if _ext[6]  else 0   # Total assets ₹Cr
                _tl_v       = float(_ext[7])  if _ext[7]  else 0   # Total liabilities ₹Cr
                _re_v       = float(_ext[8])  if _ext[8]  else 0   # Retained earnings ₹Cr
                _wc_v       = float(_ext[9])  if _ext[9]  else 0   # Working capital ₹Cr
                _inv_d      = float(_ext[10]) if _ext[10] else 0   # Inventory days
                _rec_d      = float(_ext[11]) if _ext[11] else 0   # Receivable days
                _pay_d      = float(_ext[12]) if _ext[12] else 0   # Payable days
                # v10.7 FIX: Publish forensic inputs WITHOUT clobbering v10.4 inline-fetched values.
                # The DB columns ebit_cr/int_expense_cr/etc. are never populated by backfill_history
                # (they only exist in schema). So _ext[3]..[12] are always 0 from DB.
                # Previously these direct assignments overwrote real values from the v10.4 inline
                # fetcher at line ~606 with zeros, causing Int Coverage / CCC Days / Altman Z to
                # show '—' for all stocks. Now we only overwrite if the DB value is actually > 0
                # (which only happens if a future data source populates these columns).
                def _fvn0(v):
                    return _fig.num(v) or 0
                def _pub(key, db_val):
                    if db_val and db_val != 0:
                        stock[key] = db_val
                    # else: leave stock[key] as-is (preserves v10.4 inline fetcher's value)
                _pub("operating_cf_cr",      op_cf_v)
                _pub("curr_assets_cr",       curr_ass_v)
                _pub("curr_liab_cr",         curr_liab_v)
                _pub("ebit_cr",              _ebit_v)
                _pub("int_expense_cr",       _intx_v)
                _pub("capex_cr",             _capex_v)
                _pub("total_assets_cr",      _ta_v)
                _pub("total_liab_cr",        _tl_v)
                _pub("retained_earnings_cr", _re_v)
                _pub("working_cap_cr",       _wc_v)
                _pub("inventory_days",       _inv_d)
                _pub("receivable_days",      _rec_d)
                _pub("payable_days",         _pay_d)
                # v17.26: the last 12 months, and the last day of the latest quarter
                _pub("ebitda_ttm_cr",  _fvn0(_ext[13]))
                _pub("revenue_ttm_cr", _fvn0(_ext[14]))
                stock["q_end"] = str(_ext[15] or "") or "—"
                def _fv(v):
                    try:
                        f = float(v) if v is not None else 0.0
                        return round(f, 4) if f != 0 else "—"
                    except (ValueError, TypeError):
                        return "—"
                def _fvn(v):  # numeric version — returns 0 not "—" for safe float ops
                    try:
                        return float(v) if v is not None else 0.0
                    except (ValueError, TypeError):
                        return 0.0
                # ── Units (v17.26): stored in percent, D/E in percent of equity.
                # Converted by analysis/figure_check.py; never guessed from the size
                # of the number ("below 2 is a fraction" showed a ROE of 1.74 % as 174 %).
                _pct = _fig.percent
                # v17.26.2: every price-based figure at the close of the trading day, not at
                # Yahoo's price when they were fetched. Only for the row of that fetch.
                if _px_day and str(_ext[16] if len(_ext) > 16 else "") == _px_day:
                    if _px_k is None:
                        pe = pb = ps_v = fcfy_v = dy = ey = 0
                        stock["pb_unknown"] = True
                    else:
                        pe, pb, ps_v, fcfy_v, dy = _fig.at_close(_px_k, pe, pb, ps_v, fcfy_v, dy)
                        if _eps_at > 0 and _sf(stock.get("close"), 0) > 0:
                            ey = round(_eps_at / _sf(stock.get("close"), 0) * 100, 2)
                _de_now = _fig.debt_to_equity(de, td, cash_v)     # None = not known

                # v17.26.1: P/E and P/B before anything is worked out from them. After a
                # split Yahoo's figure per share can still count the old shares.
                _f_shares = _share_f.get(sym, 1.0)
                _pe_new, _pe_how = _fig.price_to_earnings(pe, _f_shares, ps_v, nm)
                if _pe_how:
                    print(f"   🔧 {sym}: P/E {_fvn(pe):.2f} → {_pe_new:.2f} (split / bonus ×{_f_shares:g})")
                    pe, ey = _pe_new, round(100 / _pe_new, 4)
                    stock["pe"] = _pe_new if _pe_new < 500 else "—"
                    if _sf(stock.get("close"), 0) > 0:
                        stock["eps"] = round(_sf(stock.get("close"), 0) / _pe_new, 4)
                _pb_new, _pb_how = _fig.price_to_book(
                    pb, _f_shares, roe if len(history) >= _fig.LISTED_LONG else None,
                    ey, _de_now, td, stock.get("mcap_cr"))
                if _pb_how:
                    print(f"   🔧 {sym}: P/B {_fvn(pb):.2f} → "
                          + (f"{_pb_new:.2f} (split / bonus ×{_f_shares:g})" if _pb_new else "— (contradicted by the company's totals)"))
                    stock["pb_unknown"] = _pb_how == "unknown"
                    pb = _pb_new or 0

                # Profitability
                # When yfinance has no direct data (roe=0), derive from available ratios:
                # ROE = earnings_yield × PB  (EPS/CMP × CMP/BVPS = EPS/BVPS)
                _roe_direct = _fvn(roe)
                _roa_direct = _fvn(roa)
                _ey_v = _fvn(ey)   # earnings yield %
                _pb_v = _fvn(pb)   # price/book
                _de_ratio = _de_now or 0

                if _roe_direct != 0:
                    _roe_display = _pct(roe)
                elif _ey_v > 0 and _pb_v > 0:
                    # Derived: ROE ≈ earnings_yield × PB (reasonable approximation)
                    _roe_derived = round(_ey_v * _pb_v, 2)
                    # v10.15 FIX #1: store as number (float), not f-string.
                    # Prior f"{_roe_derived}" produced '12.47' (string) which
                    # Excel stored as text — broke sort, filter, and conditional
                    # formatting on the ROE column.
                    _roe_display = _roe_derived if 0 < _roe_derived < 100 else "—"
                else:
                    _roe_display = "—"
                stock.setdefault("roe", _roe_display)
                # Store numeric ROE for scoring
                _roe_num_val = _fig.num(_roe_display) or 0

                if _roa_direct != 0:
                    # v12.4: inline clamp — _clamp_pct is defined below this
                    # block, so we apply the bound here directly. Same
                    # [-100, 100] window as npm/ebitda_margin for consistency.
                    _roa_disp = _pct(roa)
                    if isinstance(_roa_disp, (int, float)):
                        _roa_disp = round(max(-100, min(100, _roa_disp)), 2)
                    stock.setdefault("roa", _roa_disp)
                elif _roe_num_val > 0 and _de_ratio >= 0:
                    # Derived: ROA ≈ ROE / (1 + D/E)
                    _roa_derived = round(_roe_num_val / (1 + _de_ratio), 2)
                    # v10.15 FIX #1: same string→number fix as ROE above.
                    stock.setdefault("roa", _roa_derived if 0 < _roa_derived < 100 else "—")
                else:
                    stock.setdefault("roa", "—")

                # ROCE: not available from yfinance — derive if possible
                # ROCE ≈ ROE × equity / (equity + net_debt)
                # Simplified: ROCE ≈ ROE / (1 + nd_ebitda × ebitda_margin/100) — too complex
                # Just show "—" if no direct data
                # ROCE: not in yfinance — derive from available metrics
                # ROCE = EBIT / Capital_Employed
                # Approximation: ROCE ≈ EBITDA_margin × (Revenue/Capital_Employed)
                # Revenue ≈ MCap / P_S_ratio; Capital_Employed ≈ MCap/PB + Total_Debt
                _roce_direct = _fvn(roce)
                if _roce_direct != 0:
                    stock.setdefault("roce", _fv(roce))
                else:
                    # Method 1: if ebitda_margin and P/S available → compute Revenue, then EBIT
                    _em_v   = _fvn(em)   # ebitda margin %
                    _ps_v   = _fvn(ps_v) # P/S ratio
                    _mcap_r = _fvn(stock.get("mcap_cr", 0))
                    _pb_r   = _fvn(pb)
                    _td_r   = _fvn(stock.get("total_debt", 0)) if stock.get("total_debt") not in ("—", None) else 0
                    _em_pct = _em_v
                    if _em_pct > 0 and _ps_v > 0 and _mcap_r > 0 and _pb_r > 0:
                        _rev_cr   = _mcap_r / _ps_v                     # Revenue ₹Cr
                        _ebit_cr  = _rev_cr * (_em_pct * 0.85) / 100    # EBIT ≈ EBITDA × 0.85
                        _equity_cr = _mcap_r / _pb_r                    # Book equity ₹Cr
                        _cap_emp  = _equity_cr + max(_td_r, 0)          # Capital Employed
                        if _cap_emp > 0:
                            _roce_calc = round(_ebit_cr / _cap_emp * 100, 2)
                            stock.setdefault("roce", _roce_calc if 0 < _roce_calc < 200 else "—")
                        else:
                            stock.setdefault("roce", "—")
                    else:
                        stock.setdefault("roce", "—")
                # v12.4: bounds-clamp profitability to plausible margins.
                # yfinance occasionally feeds absurd values (NPM > 100 %,
                # ROA > 100 %) on thin-revenue / one-time-gain rows; six
                # stocks in the previous run had NPM 126–189 %. Clamp the
                # display string AND the numeric scoring inputs.
                _clamp_pct = _fig.percent

                stock.setdefault("gross_margin",  _clamp_pct(gm,    0,  100))
                stock.setdefault("ebitda_margin", _clamp_pct(em, -100,  100))
                stock.setdefault("npm",           _clamp_pct(nm, -100,  100))

                # Numeric versions for scoring (never "—", always float)
                # v17.26: the ROE that is shown, also when it had to be worked out from
                # earnings yield x P/B; that one used to be shown but scored as 0.
                _roe_raw = _fig.num(_roe_display) or 0
                _gm_raw  = _fvn(gm)
                _nm_raw  = _fvn(nm)

                # Same bounds clamp on numeric copies so scoring isn't
                # blown up by outliers.
                stock["roe_num"] = round(max(-100, min(100,  _roe_raw)), 2)
                stock["gm_num"]  = round(max(   0, min(100,  _gm_raw)),  2)
                stock["nm_num"]  = round(max(-100, min(100,  _nm_raw)),  2)
                # ── Proxy F-Score (0-9) ──────────────────────────────────────
                # IMPORTANT: use local tuple variables (roa, fcf, de, cr, gm,
                # roe, cash_v, rev_yoy_v, pat_yoy_v) — they are unpacked from
                # the FM tuple above and ARE available here.
                # Do NOT use stock.get() for these — the stock dict fields
                # (stock["roa"], stock["fcf"] etc.) are only written ~50 lines
                # below this block, so stock.get() would read zeros → score = 2.
                _pf_roa  = _fvn(roa)        # ROA directly from FM tuple
                _pf_fcf  = _fvn(fcf)        # FCF directly from FM tuple
                _pf_pat  = _fvn(pat_yoy_v)  # PAT YoY from extended FM cols
                _pf_de   = 99.0 if _de_now is None else _de_now   # D/E ratio, high if not known
                _pf_cr   = _fvn(cr)         # Current ratio from FM tuple
                _pf_gm   = stock["gm_num"]  # Gross margin — set 2 lines above this block
                _pf_rev  = _fvn(rev_yoy_v)  # Revenue YoY from extended FM cols
                _pf_roe  = stock["roe_num"]  # ROE — set 2 lines above this block
                _pf_cash = _fvn(cash_v)     # Cash from FM tuple
                _pf_score = (
                    (1 if _pf_roa  > 0   else 0) +   # P1: profitable (ROA > 0)
                    (1 if _pf_fcf  > 0   else 0) +   # P2: positive FCF
                    (1 if _pf_pat  > 0   else 0) +   # P3: growing earnings (PAT YoY > 0)
                    (1 if _pf_de   < 1.0 else 0) +   # P4: low leverage (D/E < 1)
                    (1 if _pf_cr   > 1.0 else 0) +   # P5: liquid (Current Ratio > 1)
                    (1 if _pf_gm   > 15  else 0) +   # P6: decent gross margin (>15%)
                    (1 if _pf_rev  > 0   else 0) +   # P7: growing revenue (Rev YoY > 0)
                    (1 if _pf_roe  > 10  else 0) +   # P8: good ROE (>10%)
                    (1 if _pf_cash > 0   else 0)     # P9: has cash
                )
                # Require at least 4 real data points to avoid defaulting to DB value
                _pf_data_count = sum(1 for v in [_pf_roa, _pf_fcf, _pf_de, _pf_gm, _pf_roe]
                                     if v not in (0, 99.0))
                if _pf_data_count >= 3:
                    stock["piotroski_f"] = _pf_score
                else:
                    stock.setdefault("piotroski_f", _fv(pf))  # fallback to DB value or "—"
                # Forensics — no free source for true Piotroski/Altman/Beneish
                stock.setdefault("altman_z",     _fv(az))
                stock.setdefault("beneish_m",    _fv(bm))
                # Growth CAGRs — not available from yfinance
                stock.setdefault("rev_cagr_1y",  _fv(rc1))
                stock.setdefault("rev_cagr_3y",  _fv(rc3))
                stock.setdefault("pat_cagr_1y",  _fv(pc1))
                stock.setdefault("pat_cagr_3y",  _fv(pc3))
                stock.setdefault("rev_yoy",      _fv(rev_yoy_v))
                stock.setdefault("pat_yoy",      _fv(pat_yoy_v))
                # ── Quarterly NPM / Margin Expansion (from DB via backfill) ──
                stock.setdefault("npm_q1",  _fv(npm_q1_v))
                stock.setdefault("npm_q2",  _fv(npm_q2_v))
                stock.setdefault("npm_q3",  _fv(npm_q3_v))
                # margin_expansion stored as INTEGER 0/1 in DB; display as YES/NO
                stock.setdefault("margin_expansion",
                                 "YES" if int(_fvn(mexp_v)) == 1 else "NO")
                # ── Latest quarter (₹ Crore) ─────────────────────────────────
                stock.setdefault("q_rev",    _fv(q_rev_v))
                stock.setdefault("q_pat",    _fv(q_pat_v))
                stock.setdefault("q_ebitda", _fv(q_ebitda_v))
                # ── EBITDA CAGR 1Y (not in old rc1..pc3 vars) ────────────────
                stock.setdefault("ebitda_cagr_1y", _fv(ebitda_c1_v))
                # Financial Health — with unit fixes
                # D/E as a ratio. Not known → "—" and no de_ratio_num, which every
                # score reads as neutral (it used to count as "no debt": Storm +2).
                stock["debt_equity"] = "—" if _de_now is None else _de_now
                if _de_now is not None:
                    stock["de_ratio_num"] = _de_now
                stock["cr_num"]       = round(_fvn(cr), 3)      # current ratio numeric
                stock["pe_num"]       = round(_fvn(pe), 2)      # PE numeric
                # Current Ratio: direct assignment so it always gets best value
                _cr_direct = _fvn(cr)
                _qr_direct = _fvn(qr_v)
                _ca = _fvn(curr_ass_v)
                _cl = _fvn(curr_liab_v)
                if _cr_direct > 0:
                    _cr_display = round(_cr_direct, 3)
                elif _ca > 0 and _cl > 0:
                    _cr_display = round(_ca / _cl, 3)
                else:
                    _cr_display = "—"
                stock["current_ratio"] = _cr_display   # direct assignment
                stock["cr_num"] = _cr_display if isinstance(_cr_display, (int,float)) else                                   (_cr_direct if _cr_direct > 0 else 0)

                # Quick Ratio: direct assignment
                if _qr_direct > 0:
                    stock["quick_ratio"] = round(_qr_direct, 3)
                elif _cr_display != "—" and float(str(_cr_display)) > 0:
                    stock["quick_ratio"] = round(float(str(_cr_display)) * 0.85, 3)
                else:
                    stock["quick_ratio"] = "—"
                # Total Debt: direct assignment (not setdefault) so it always overwrites
                # even if a previous 0 was set from BS engine or prior iteration
                _td_val  = _fvn(td)
                _de_r2   = _de_now or 0
                _pb_v2   = _fvn(pb)
                _mcap_v2 = _fvn(stock.get("mcap_cr", 0))
                if _td_val > 0:
                    stock["total_debt"] = round(_td_val, 2)
                elif _de_r2 == 0 and _fvn(pe) > 0:
                    stock["total_debt"] = 0          # confirmed zero-debt
                elif _de_r2 > 0 and _pb_v2 > 0 and _mcap_v2 > 0:
                    stock["total_debt"] = round(_de_r2 * (_mcap_v2 / _pb_v2), 2)
                else:
                    stock.setdefault("total_debt", "—")
                stock.setdefault("cash",         _fv(cash_v) if _fvn(cash_v) > 0 else "—")
                # FCF: direct assignment, 3-tier fallback
                _fcf_direct   = _fvn(fcf)
                _op_cf        = _fvn(op_cf_v)
                _mcap_for_fcf = _fvn(stock.get("mcap_cr", 0))
                _ps_for_fcf   = _fvn(ps_v)
                _em_for_fcf   = _fvn(em)
                _em_pct_fcf   = _em_for_fcf

                if _fcf_direct != 0:
                    stock["fcf"]  = round(_fcf_direct, 2)
                    _fcf_use = _fcf_direct
                elif _op_cf != 0:
                    stock["fcf"]  = round(_op_cf, 2)
                    _fcf_use = _op_cf
                elif _ps_for_fcf > 0 and _em_pct_fcf > 3 and _mcap_for_fcf > 0:
                    # Derive: FCF ≈ Revenue × EBITDA_margin; Revenue = MCap/P_S
                    _rev_est = _mcap_for_fcf / _ps_for_fcf
                    _fcf_est = round(_rev_est * (_em_pct_fcf / 100) * 0.7, 2)  # 70% of EBITDA
                    stock["fcf"]  = _fcf_est
                    _fcf_use = _fcf_est
                else:
                    stock["fcf"] = "—"
                    _fcf_use = 0

                # FCF Yield = FCF / MCap × 100
                _fcfy_direct = _fvn(fcfy_v)
                if _fcfy_direct > 0:
                    stock["fcf_yield"] = round(_fcfy_direct, 4)
                elif _fcf_use != 0 and _mcap_for_fcf > 0:
                    stock["fcf_yield"] = round(_fcf_use / _mcap_for_fcf * 100, 4)
                else:
                    stock["fcf_yield"] = "—"
                stock.setdefault("nd_ebitda",    _fv(nde))
                stock.setdefault("int_coverage", _fv(ic))
                # Valuation ratios — only show if yfinance returned a value
                # v10.16 (Option B): display "—" when value at/above threshold
                # (tiny-denominator noise). Thresholds: P/S, EV/EBITDA > 500 → "—".
                # Backed by v10.16 _yf_ratio cap of 500 in backfill_history; values
                # at 500 signal "yfinance computed a huge ratio, clamp applied" —
                # honest display is "—" not a specific number users could misread.
                _ps_raw = _fvn(ps_v)
                _ev_raw = _fvn(ev_v)
                stock.setdefault(
                    "ps",
                    _fv(ps_v) if 0 < _ps_raw < 500 else "—"
                )
                stock.setdefault(
                    "ev_ebitda",
                    _fv(ev_v) if 0 < _ev_raw < 500 else "—"
                )
                # PEG Ratio — 4-tier fallback for maximum coverage
                # v10.16 (Option B): threshold lowered 100 → 50 for "—" display.
                # PEG > 50 means P/E divided by near-zero growth — pure arithmetic
                # noise, not investment signal. Same philosophy as PE/EV clamps.
                _peg_raw  = _fvn(peg_v)
                _pe_v     = _fvn(pe)
                _pat_g    = _fvn(pat_yoy_v)   # PAT YoY % from earningsGrowth
                _rev_g    = _fvn(rev_yoy_v)   # Rev YoY % from revenueGrowth
                # Tier 1: direct yfinance pegRatio
                if 0 < _peg_raw < 50:
                    stock.setdefault("peg", round(_peg_raw, 2))
                # Tier 2: PE / PAT growth — must yield PEG < 50 to count
                elif _pe_v > 0 and _pat_g > 0:
                    _peg_t2 = round(_pe_v / _pat_g, 2)
                    stock.setdefault("peg", _peg_t2 if _peg_t2 < 50 else "—")
                # Tier 3: PE / Rev growth (proxy when PAT growth unavailable)
                elif _pe_v > 0 and _rev_g > 0:
                    _peg_t3 = round(_pe_v / _rev_g, 2)
                    stock.setdefault("peg", _peg_t3 if _peg_t3 < 50 else "—")
                # Tier 4: PE / sustainable growth rate (ROE × retention ratio)
                # g = ROE × (1 - payout_ratio/100) — standard Gordon growth
                elif _pe_v > 0:
                    _roe_for_peg = _fvn(stock.get("roe_num", 0)) or                                    (_fvn(ey) * _fvn(pb) if _fvn(ey)>0 and _fvn(pb)>0 else 0)
                    _pay_for_peg = _fvn(payout_v)
                    if _roe_for_peg > 0:
                        _ret  = 1 - min(_pay_for_peg / 100, 0.9)  # retention ratio
                        _g_sg = _roe_for_peg * _ret               # sustainable growth %
                        if _g_sg > 0:
                            _peg_t4 = round(_pe_v / _g_sg, 2)
                            stock.setdefault("peg", _peg_t4 if _peg_t4 < 50 else "—")
                        else:
                            stock.setdefault("peg", "—")
                    else:
                        stock.setdefault("peg", "—")
                else:
                    stock.setdefault("peg", "—")
                # P/CF: 4-tier fallback for maximum coverage
                _fy_pcf   = _fvn(fcfy_v)
                _fcf_raw  = _fvn(fcf)
                _opcf_raw = _fvn(op_cf_v)
                _mcap_v   = _fvn(stock.get("mcap_cr", 0))
                _ps_pcf   = _fvn(ps_v)
                _em_pct_pcf = _fvn(em)                      # EBITDA margin %
                # Tier 1: FCF yield (most precise)
                if _fy_pcf > 0:
                    stock.setdefault("p_cf", round(100.0 / _fy_pcf, 1))
                # Tier 2: MCap / Operating CF (standard)
                elif _opcf_raw > 0 and _mcap_v > 0:
                    stock.setdefault("p_cf", round(_mcap_v / _opcf_raw, 1))
                # Tier 3: MCap / FCF
                elif _fcf_raw > 0 and _mcap_v > 0:
                    stock.setdefault("p_cf", round(_mcap_v / _fcf_raw, 1))
                # Tier 4: P/S ÷ EBITDA_margin (derived proxy)
                # P/CF ≈ (MCap/Revenue) / EBITDA_margin = P/S / em
                # Valid because Operating CF ≈ Revenue × EBITDA_margin for most businesses
                elif _ps_pcf > 0 and _em_pct_pcf > 3:
                    _pcf_derived = round(_ps_pcf / (_em_pct_pcf / 100), 1)
                    stock.setdefault("p_cf", _pcf_derived if 1 < _pcf_derived < 500 else "—")
                else:
                    stock.setdefault("p_cf", "—")
                # v10.16 (Option B): PE and PB display thresholds — show "—"
                # when at/above 500 because those values indicate near-zero EPS
                # or near-zero book value where the ratio is mathematical noise.
                # pe_num / pb_num (numeric keys, set earlier at line ~1340) keep
                # the clamped numeric value for scoring — scoring engine still
                # uses those via _sf() which coerces "—" → 0 defensively.
                # Display key "pe" / "pb" goes to the Excel column directly.
                _pe_raw = _fvn(pe)
                _pb_raw = _fvn(pb)
                stock.setdefault("pe", _pe_raw if 0 < _pe_raw < 500 else "—")
                stock.setdefault("pb", _pb_raw if abs(_pb_raw) > 0 and abs(_pb_raw) < 500 else "—")
                # v17.26: assigned, not setdefault. Section 3A had already put a 0 here
                # (profit per share is not loaded yet), so until the very end of the run
                # the yield was 0 and the self-check had nothing to compare with.
                stock["earnings_yield"] = stock["earn_yield"] = _fvn(ey)
                # v17.23: stored in percent and used as it is. The old guess ("below 1
                # must be a fraction") showed a 0.11 % yield as 11 %.
                # v10.9: no dividend → "—".
                _dy_raw = _fvn(dy)
                stock["div_yield"] = round(_dy_raw, 2) if _dy_raw > 0 else "—"
                stock.setdefault("payout_ratio",  _fv(payout_v) if _fvn(payout_v) > 0 else "—")

            # Enrich from shareholding
            if sym in _sh_map:
                pro, proq, pled, pledd, fii, fiiq, dii, diiq, pub = _sh_map[sym]
                def _fv2(v):  # display: "—" for zero/None
                    try:
                        f = float(v) if v is not None else 0.0
                        return round(f, 2) if f != 0 else "—"
                    except (ValueError, TypeError):
                        return "—"
                def _fv2n(v):  # numeric: 0 for zero/None (safe for float())
                    try:
                        return float(v) if v is not None else 0.0
                    except (ValueError, TypeError):
                        return 0.0
                stock.setdefault("promoter_pct",    _fv2n(pro))   # used in float() calcs
                stock.setdefault("promoter_qoq",    _fv2(proq))
                stock.setdefault("pledge_pct",      _fv2n(pled))  # used in float() calcs
                stock.setdefault("pledge_direction",pledd or "—")
                stock.setdefault("fii_pct",         _fv2n(fii))   # used in float() calcs
                stock.setdefault("fii_qoq",         _fv2(fiiq))
                stock.setdefault("dii_pct",         _fv2n(dii))
                stock.setdefault("dii_qoq",         _fv2(diiq))
                stock.setdefault("public_float",    _fv2(pub))

            # Enrich from technical_indicators
            if sym in _ti_map:
                sma200, st, adx, rsi, macd_s, stk, mfi, obv_s, vwap_s, s1, s2, r1, r2, atr14, atr_baseline = _ti_map[sym]
                # v17.26.1: "could not be computed" is stored as 0; shown and read as "—"
                stock.update(_fig.indicators(sma200, st, adx, rsi, macd_s, stk, mfi, obv_s, vwap_s,
                                             s1, s2, r1, r2, stock.get("close")))
                # v14.6: ATR-14 used downstream by multi-factor SL/T derivation
                stock["atr_14"]     = round(float(atr14), 2) if atr14 else 0
                # v15.0: 252-day baseline ATR for regime detection (extended
                # from v14.7's 60-day; uses full 400-day price retention).
                # Key kept as atr_baseline_60d for backward compat with any
                # external readers; the value is now actually 252-day avg.
                stock["atr_baseline_60d"] = round(float(atr_baseline), 2) if atr_baseline else 0

            # ── Technical alignment bonus for priority_score ─────────────────
            # Rewards stocks where Supertrend AND MACD are both BUY
            # This helps them rank higher in Stage 3 priority sort
            _st_pa   = str(stock.get("supertrend",  "NEUTRAL")).upper()
            _macd_pa = str(stock.get("macd_signal", "NEUTRAL")).upper()
            _ps_curr = _sf(stock.get("priority_score", 0), 0)
            if "BUY" in _st_pa and "BUY" in _macd_pa:
                stock["priority_score"] = round(_ps_curr + 8, 2)   # both aligned → +8
            elif "BUY" in _st_pa or "BUY" in _macd_pa:
                stock["priority_score"] = round(_ps_curr + 3, 2)   # one signal → +3
            elif "SELL" in _st_pa and "SELL" in _macd_pa:
                stock["priority_score"] = round(max(0, _ps_curr - 5), 2)  # both sell → -5

            # ── Sector Stage: recomputed HERE after RSI/MACD/Supertrend loaded ──
            _rsi_rs2  = _sf(stock.get("rsi",   50), 50)
            _macd_rs2 = str(stock.get("macd_signal", "NEUTRAL")).upper()
            _st_rs2   = str(stock.get("supertrend",  "NEUTRAL")).upper()
            _sec_ret2 = _sf(stock.get("4w_chg", 0), 0)
            _2w_ret2  = _sf(stock.get("2w_chg", 0), 0)
            _del_rs2  = _sf(stock.get("delivery_pct", 0), 0)
            _vol_rs2  = _sf(stock.get("vol_ratio", 1.0), 1.0)
            if _rsi_rs2 > 70 and _sec_ret2 > 5:
                stock["rotation_stage"] = "STAGE 3 — MOMENTUM PEAK"
            elif _rsi_rs2 > 70 and "SELL" in _macd_rs2:
                stock["rotation_stage"] = "STAGE 4 — DISTRIBUTION"
            elif _sec_ret2 < -3 and _rsi_rs2 < 45:
                stock["rotation_stage"] = "STAGE 4 — DISTRIBUTION"
            elif "BUY" in _st_rs2 and "BUY" in _macd_rs2 and _sec_ret2 > 2:
                stock["rotation_stage"] = "STAGE 2 — CONFIRMED UPTREND"
            elif 40 < _rsi_rs2 <= 58 and "BUY" in _macd_rs2 and _2w_ret2 > _sec_ret2:
                stock["rotation_stage"] = "STAGE 1 — EARLY ACCUMULATION"
            elif _del_rs2 >= 65 and _vol_rs2 >= 1.8 and _rsi_rs2 < 60:
                stock["rotation_stage"] = "STAGE 1 — EARLY ACCUMULATION"
            else:
                stock["rotation_stage"] = "NEUTRAL"

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.3b (v17.13): NSE SNAPSHOT FALLBACK for pledge / DII / FII
        # NSE serves a residential IP (your laptop: 200 OK) but blocks GitHub's
        # datacenter IPs, so the live pledge/shareholding calls above return
        # nothing on Actions. fetch_nse_local.py (run by hand on your machine)
        # commits data/nse_snapshot.json; here it is validated (schema +
        # freshness ≤ 14d) and used ONLY to fill values still blank after the
        # live attempts. Live data is never overwritten. Missing / stale /
        # malformed → ignored, one log line, pledge/DII stay — as before.
        # Placed BEFORE 5A.4 so the QoQ recompute and spike guard see the
        # filled values. Fully non-fatal.
        # ─────────────────────────────────────────────────────────────────────
        _snap = {}
        _nse_snap_meta = {}   # v17.13.6: always bound; filled if snapshot used
        try:
            from ingestion.nse_snapshot import load_snapshot, apply_snapshot
            _snap = load_snapshot()
            if _snap:
                _sc = apply_snapshot(final_100_list, _snap)
                # v17.13.6: provenance for the Excel header ("pledge data as of …").
                _nse_snap_meta = {"fetched": _snap.get("_fetched_display", ""),
                                  "age_days": _snap.get("_age_days", None),
                                  "pledge_n": len(_snap.get("pledge", {}) or {}),
                                  "share_n":  len(_snap.get("shareholding", {}) or {})}
                print(f"   📌 NSE snapshot applied to blanks: pledge {_sc['pledge']} · "
                      f"DII {_sc['dii']} · FII {_sc['fii']} · promoter % from the NSE filing: {_sc['promoter']}")
        except Exception as _snape:
            print(f"   ⚠️  NSE snapshot fallback skipped (non-fatal): {_snape}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.4: OWNERSHIP CHANGES (v17.24)
        # All holdings are loaded now. One module sets promoter / FII / DII QoQ
        # and the pledge direction, each only between two figures from the same
        # source about a quarter apart (analysis/ownership_change.py). Before,
        # promoter QoQ compared an NSE filing with a Yahoo estimate, FII QoQ
        # could use a baseline of any age, and the pledge direction was computed
        # in Section 3, before today's pledge % existed.
        # ─────────────────────────────────────────────────────────────────────
        try:
            from analysis.ownership_change import apply_ownership_changes
            _own = apply_ownership_changes(
                final_100_list, historical_map,
                (_snap or {}).get("shareholding"), target_date)
            print(f"👥 [Section 5A.4] Ownership changes: promoter {_own['promoter']} (NSE filings) · "
                  f"FII {_own['fii']} (Yahoo, about 90 days apart) · pledge direction "
                  f"{_own['pledge']} of {len(final_100_list)} stocks — the rest show —")
        except Exception as _owe:
            print(f"   ⚠️  Ownership changes skipped (non-fatal): {_owe}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.4b — v10.15 POST-RECOMPUTE CLEANUP (FIX #5/#6)
        # ─────────────────────────────────────────────────────────────────────
        # pledge_pct and dii_pct are 0 when no source had them; show "—", not a
        # measured zero. (The QoQ part of this block moved to 5A.4 in v17.24:
        # a 0 there is now a real "no change".)
        for stock in final_100_list:
            # v10.15 FIX #6: honest display for known-unavailable fields.
            # Pledge %: NSE pledge data reaches the cloud run only through the
            # weekly local snapshot (Section 5A.3b, ≤ 14 days old).
            # DII %: no free source — NSE's corp-info endpoint is retired and
            # the live endpoint gives promoter vs public only (v17.13.3).
            # 0.0 in these fields almost always means "unknown", not
            # "measured zero". Display "—" so users don't misread 0.
            _pl = stock.get("pledge_pct", 0)
            if isinstance(_pl, (int, float)) and float(_pl) == 0.0:
                stock["pledge_pct"] = "—"
            _di = stock.get("dii_pct", 0)
            if isinstance(_di, (int, float)) and float(_di) == 0.0:
                stock["dii_pct"] = "—"

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.4c: SELF-CHECK OF THE FIGURES (v17.26)
        # A figure that contradicts the stock's own other figures becomes "—"
        # here, before anything scores it (analysis/figure_check.py).
        # ─────────────────────────────────────────────────────────────────────
        _fig_result = _fig.check_all(final_100_list)
        print(f"🔎 [Section 5A.4c] Figures checked against each other: "
              f"{_fig_result['ok']} of {_fig_result['stocks']} stocks OK · compared: "
              + " · ".join(f"{_k} {_n}" for _k, _n in _fig_result["compared"].items()))
        for _fs_sym, _fs_bad in _fig_result["flags"].items():
            print(f"   ⚠️  {_fs_sym}: {', '.join(_fs_bad)} left out")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.5: FORENSICS RE-RUN (v10.2)
        # After Section 5 enrichment, stock dicts now carry the forensic
        # inputs (ebit_cr, int_expense_cr, total_assets_cr, etc.) pulled from
        # fundamental_metrics. Re-run the engine here so Altman Z, Beneish M,
        # ND/EBITDA, Int Coverage, Capex/Rev, Earn Quality, CCC Days have
        # actual computed values (not the "—" placeholders from the first
        # Section 3 pass where the DB hadn't been read yet).
        # ─────────────────────────────────────────────────────────────────────
        print("🔬 [Section 5A.5] Re-running Forensics with enriched DB data...")
        _forensics_populated = 0
        for stock in final_100_list:
            try:
                _before = stock.get("altman_z", "—")
                stock.update(forensics.calculate_accounting_forensics(stock))
                if stock.get("altman_z", "—") not in ("—", 0, 0.0):
                    _forensics_populated += 1
            except Exception as _fe:
                # Never crash the pipeline on forensic errors — log and continue
                print(f"   ⚠️  Forensics re-run failed for {stock.get('symbol','?')}: {_fe}")
        print(f"   ✅ Forensics populated for {_forensics_populated}/{len(final_100_list)} stocks")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5B: FAIR VALUE ENGINE
        # ─────────────────────────────────────────────────────────────────────
        from analysis.fair_value_engine import FairValueEngine
        fv_engine = FairValueEngine()
        for stock in final_100_list:
            beta       = _sf(stock.get("beta", 1.0), 1.0)
            growth_3yr = _sf(stock.get("pat_cagr_3y",
                               stock.get("rev_cagr_3y", 10)), 10)

            # Derive BVPS from PB and CMP if not available
            if not stock.get("bvps"):
                pb  = _sf(stock.get("pb", 0), 0)
                cmp = _sf(stock.get("close", 0), 0)
                if pb > 0 and cmp > 0:
                    stock["bvps"] = round(cmp / pb, 2)

            # Derive EPS from PE and CMP if not already set
            if not stock.get("eps"):
                pe  = _sf(stock.get("pe", 0), 0)
                cmp = _sf(stock.get("close", 0), 0)
                if pe > 0 and cmp > 0:
                    stock["eps"] = round(cmp / pe, 2)

            models    = fv_engine.calculate_all_models(stock, beta, growth_3yr)
            fv_result = fv_engine.get_composite_fair_value(
                models, _sf(stock.get("close", 1), 1)
            )
            stock.update(models)
            stock.update(fv_result)

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 5A.6 (v17.9): NEWS / CATALYST SENTIMENT
        # Fills the news_sentiment input BEFORE the scoring loop (Section 6). An
        # informed POSITIVE/NEGATIVE signal adds to or takes from the score (v17.28);
        # stocks with no news are scored without the sentiment part.
        # Fully fail-safe: any error leaves scores exactly as they were.
        # Set NEWS_SENTIMENT_SHADOW=1 to compute+log without touching scores.
        # v17.27: after the fair value, because each judged stock costs an LLM call:
        # the first 100 stocks and open Gold picks (v17.28: also when they are among
        # today's stocks themselves), of the others only
        # those that meet every Gold condition that does not wait for the score.
        # ─────────────────────────────────────────────────────────────────────
        try:
            from analysis.news_sentiment import enrich_stocks_with_news, mark_not_read
            from reporting.excel_generator import can_still_be_gold
            _extra = [s for s in final_100_list if not (s.get("in_core") or s.get("_held_monitor") or s.get("_open_pick"))]
            for stock in _extra:
                _refresh_risk_guard(stock)
            _near = can_still_be_gold(_extra)
            _rest = [s for s in _extra if s.get("symbol") not in _near]
            print(f"   📰 News scope: {len(final_100_list) - len(_extra)} stocks as before + {len(_near)} of "
                  f"{len(_extra)} others that can still become a Gold pick" + (f": {', '.join(sorted(_near))}" if _near else ""))
            mark_not_read(_rest)
            _skip = {id(s) for s in _rest}
            enrich_stocks_with_news([s for s in final_100_list if id(s) not in _skip])
        except Exception as _nse:
            print(f"   ⚠️  News sentiment enrichment skipped (non-fatal): {_nse}")

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 6: SCORING + KEY FIXES + PRICE TARGETS
        # ─────────────────────────────────────────────────────────────────────
        from analysis.scoring_engine import ScoringEngine
        scoring = ScoringEngine()
        for stock in final_100_list:

            # v17.23: the 3H risk guard on fresh data, BEFORE the scores that read
            # it (safety +5, composite −10). It used to be refreshed after them.
            _refresh_risk_guard(stock)

            # ── Pre-compute technical_score from real technical indicators ───
            if not stock.get("technical_score"):
                _ts = 50.0  # base
                _rsi_s  = _sf(stock.get("rsi", 50), 50)
                _adx_s  = _sf(stock.get("adx", 0), 0)
                _macd_s = str(stock.get("macd_signal", "NEUTRAL"))
                _st_s   = str(stock.get("supertrend", "NEUTRAL"))
                _vwap_s = str(stock.get("above_vwap", "—"))
                _obv_s  = str(stock.get("obv_signal", "NEUTRAL"))
                # RSI contribution
                # Session 16: added +2 for strong-but-not-overbought RSI (60-70)
                # so a truly bullish momentum stock can reach the 100 ceiling.
                if   _rsi_s > 70: _ts += 8   # still capped — overbought deserves no bonus
                elif _rsi_s > 60: _ts += 10  # sweet spot: strong + not overextended
                elif _rsi_s > 50: _ts += 4
                elif _rsi_s < 40: _ts -= 8
                elif _rsi_s < 50: _ts -= 4
                # ADX (trend strength)
                # Session 16: added a +2 tier for very strong trends (>30)
                if   _adx_s > 30: _ts += 7   # established trend
                elif _adx_s > 25: _ts += 5
                elif _adx_s > 20: _ts += 2
                # MACD
                if _macd_s == "BUY":  _ts += 6
                elif _macd_s == "SELL": _ts -= 6
                # Supertrend
                if _st_s == "BUY":  _ts += 8
                elif _st_s == "SELL": _ts -= 8
                # VWAP
                if _vwap_s == "YES": _ts += 4
                elif _vwap_s == "NO": _ts -= 2     # v17.26.1: not for "not known"
                # OBV
                if _obv_s == "RISING":  _ts += 4
                elif _obv_s == "FALLING": _ts -= 4
                # H3a: Stochastic K — oversold recovery (20-40 is accumulation zone)
                _stk_s = _sf(stock.get("stoch_k", 50), 50)
                if   20 < _stk_s <= 40:  _ts += 5   # oversold recovery — bullish
                elif _stk_s > 80:        _ts -= 3   # overbought — caution
                elif _stk_s <= 20:       _ts += 2   # deeply oversold — potential reversal
                # H3b: MFI — money flow confirmation
                _mfi_s = _sf(stock.get("mfi", 50), 50)
                if   _mfi_s > 60:        _ts += 4   # strong money inflow
                elif _mfi_s < 30:        _ts -= 3   # money outflow
                # Session 16: SMA 200 trend alignment (classic long-term trend signal
                # that was missing from the scorer). +3 when CMP above SMA 200
                # (bull regime confirmed); −3 when below (bear regime).
                _sma200 = _sf(stock.get("sma_200", 0), 0)
                _cmp_ts = _sf(stock.get("close", 0), 0)
                if   _sma200 > 0 and _cmp_ts > _sma200 * 1.02: _ts += 3   # clearly above
                elif _sma200 > 0 and _cmp_ts < _sma200 * 0.98: _ts -= 3   # clearly below
                stock["technical_score"] = max(0, min(100, round(_ts, 1)))

            # ── Pre-compute fundamental_score from available data ─────────────
            if not stock.get("fundamental_score"):
                # Use numeric keys (never "—" strings) for accurate scoring
                _s2_f  = _sf(stock.get("stage2_score", 0), 0)
                _pe_f  = stock.get("pe_num",  _sf(stock.get("pe",  0), 0))
                _roe_f = stock.get("roe_num", _sf(stock.get("roe", 0), 0))
                _de_f  = _fig.num(stock.get("debt_equity"))       # None = not known → neutral
                _cr_f  = stock.get("cr_num",  _sf(stock.get("current_ratio", 0), 0))
                _gm_f  = stock.get("gm_num",  _sf(stock.get("gross_margin", 0), 0))
                _nm_f  = stock.get("nm_num",  _sf(stock.get("npm", 0), 0))
                _pro_f = _sf(stock.get("promoter_pct", 0), 0)

                # Session 24 fix: Stage 2 baseline reduced.
                # Previously: _fs = 30.0 + (_s2_f / 30.0) * 40.0  → range 30-70
                # That made Stage 2 (pure liquidity/delivery/price/dual-listing)
                # dominate the fundamental baseline — a liquid weak stock got
                # ~70/100 before real fundamentals could contribute.
                # New: Stage 2 contributes 0-10 points above a 45 base, so the
                # baseline ranges only 45-55. True fundamentals (PE/ROE/D/E/
                # margin/growth/CAGR — +25 to -20 range) are now the primary
                # driver of fundamental_score, which is correct.
                _fs = 45.0 + (_s2_f / 30.0) * 10.0

                # PE: 5-20 excellent, 20-40 good, >60 stretched
                # v10.16 Option B: clamped values (≥500) are arithmetic noise from
                # near-zero EPS, not real "expensive" valuation. Treat as neutral —
                # neither boost nor penalty — so the scoring honestly reflects
                # "valuation unknown" rather than penalizing for what is actually
                # missing data. Same philosophy as display "—" for these cases.
                if _pe_f >= 500:
                    pass  # clamped noise → neutral
                elif 0 < _pe_f <= 20:  _fs += 12
                elif 0 < _pe_f <= 40:  _fs += 7
                elif _pe_f > 60:       _fs -= 8

                # ROE: >20% excellent, 10-20% good, <5% poor
                if   _roe_f > 20:      _fs += 12
                elif _roe_f > 10:      _fs += 6
                elif 0 < _roe_f < 5:   _fs -= 5

                # D/E ratio: <0.3 excellent, 0.3-1 ok, >2 risky
                if   _de_f is None:    pass
                elif _de_f < 0.3:      _fs += 8      # v17.26: also for a real 0 (no debt)
                elif _de_f <= 1.0:     _fs += 4
                elif _de_f > 2.0:      _fs -= 10

                # Current ratio: >2 healthy, <1 risky
                if   _cr_f > 2.0:      _fs += 6
                elif _cr_f > 1.5:      _fs += 3
                elif 0 < _cr_f < 1.0:  _fs -= 7

                # Gross margin: >40% excellent, >20% decent
                if   _gm_f > 40:       _fs += 8
                elif _gm_f > 20:       _fs += 4

                # Net margin: >15% excellent, >5% decent, negative = penalise
                if   _nm_f > 15:       _fs += 8
                elif _nm_f > 5:        _fs += 4
                elif _nm_f < 0:        _fs -= 8

                # Earnings yield: no points. It is 100 / P/E, which is scored above. The
                # lines that stood here always read 0 and never gave any (v17.26).

                # Promoter holding
                if   _pro_f > 50:      _fs += 5
                elif _pro_f > 35:      _fs += 2
                elif 0 < _pro_f < 20:  _fs -= 3

                # H1a: PAT YoY growth — earnings momentum
                _pat_f = _sf(stock.get("pat_yoy", 0), 0)
                if   _pat_f > 20:      _fs += 8
                elif _pat_f > 10:      _fs += 4
                elif _pat_f > 0:       _fs += 2
                elif _pat_f < -10:     _fs -= 7

                # H1b: Revenue YoY growth — top-line strength
                _rev_f = _sf(stock.get("rev_yoy", stock.get("revenue_growth", 0)), 0)
                if   _rev_f > 15:      _fs += 5
                elif _rev_f > 8:       _fs += 3
                elif _rev_f > 0:       _fs += 1
                elif _rev_f < -5:      _fs -= 4

                # H1c: FCF Yield — cash generation quality
                _fcf_y = _sf(stock.get("fcf_yield", 0), 0)
                if   _fcf_y > 6:       _fs += 6
                elif _fcf_y > 3:       _fs += 3
                elif _fcf_y < 0:       _fs -= 5

                # ── H2: New growth/quality fields (CAGR + margin trend) ──────
                # 3Y CAGR is a structural signal — harder to fake than 1Y YoY
                # Only applied when data is available (non-zero means yfinance fetched it)

                # H2a: PAT CAGR 3Y — sustained earnings compounding
                _pc3 = _sf(stock.get("pat_cagr_3y", 0), 0)
                if   _pc3 > 20:        _fs += 8
                elif _pc3 > 10:        _fs += 4

                # H2b: Revenue CAGR 3Y — top-line compounding (moat signal)
                _rc3 = _sf(stock.get("rev_cagr_3y", 0), 0)
                if   _rc3 > 15:        _fs += 5
                elif _rc3 > 8:         _fs += 3

                # H2c: EBITDA CAGR 1Y — operating leverage improving
                _ec1 = _sf(stock.get("ebitda_cagr_1y", 0), 0)
                if   _ec1 > 15:        _fs += 4
                elif _ec1 > 8:         _fs += 2

                # H2d: Margin Expansion — 3 consecutive quarters of rising NPM
                # Strongest single quality signal: not a one-off quarter
                _mexp = str(stock.get("margin_expansion", "NO") or "NO").upper()
                if _mexp == "YES":     _fs += 5

                # H2e: Most-recent quarterly NPM supplements static TTM margin
                # Only applies when TTM margin is missing/stale
                _npm1 = _sf(stock.get("npm_q1", 0), 0)
                _nm_f2 = _sf(stock.get("npm", _nm_f), _nm_f)
                if _npm1 > 0 and _nm_f <= 0:
                    _fs += 4            # recovering profitability not yet in TTM
                elif _npm1 > _nm_f2 * 1.1 and _nm_f2 > 0:
                    _fs += 2            # accelerating above TTM average

                stock["fundamental_score"] = max(0, min(100, round(_fs, 1)))

            # ── Piotroski F-Score (display only — populates Excel piotroski_f col) ─
            # Session 14: wire up FundamentalEngine.calculate_piotroski_f_score.
            # Pure display field — does NOT feed back into fundamental_score to
            # avoid changing scoring behaviour on existing stocks.
            # Most YoY inputs (debt prev, current_ratio prev, etc.) are not in
            # free data, so realistic output is 2-4 of 9; full 9 needs paid data.
            if "piotroski_f" not in stock or not stock.get("piotroski_f"):
                try:
                    from analysis.fundamental_engine import FundamentalEngine as _FE
                    stock["piotroski_f"] = _FE.calculate_piotroski_f_score(stock)
                except Exception:
                    stock.setdefault("piotroski_f", 0)

            # ── Safety score from pledge/debt ────────────────────────────────
            if not stock.get("safety_score"):
                _ss = 50.0
                _pled = _sf(stock.get("pledge_pct", 0), 0)
                _bet  = _sf(stock.get("beta", 1.0), 1.0)
                _de2  = stock.get("de_ratio_num", _sf(stock.get("debt_equity", 0), 0))
                if _pled > 20: _ss -= 15
                elif _pled > 10: _ss -= 7
                # Session 16: reward zero pledge (was neutral) — clean cap
                # structure is a genuine safety signal, not just an absence of risk.
                elif _pled == 0: _ss += 4
                if _bet > 1.5: _ss -= 5
                elif _bet < 0.8: _ss += 5
                if _de2 > 2.0: _ss -= 10
                elif _de2 < 0.3 and _de2 > 0: _ss += 5   # very low debt = safer
                # H2a: FCF — negative FCF is a risk signal
                _fcf_ss = _sf(stock.get("fcf", 0), 0)
                if   _fcf_ss < 0:      _ss -= 8
                elif _fcf_ss > 0:      _ss += 3
                # H2b: BS Health status from re-evaluation
                _bs_ss = str(stock.get("bs_status", "HEALTHY"))
                if   _bs_ss == "ALERT":  _ss -= 15
                elif _bs_ss == "WATCH":  _ss -= 5
                elif _bs_ss == "HEALTHY" and _fcf_ss > 0: _ss += 3
                # Margin expansion = reducing operational risk
                if str(stock.get("margin_expansion","NO") or "NO").upper() == "YES":
                    _ss += 3
                # Session 16: additional safety branches so a genuinely safe
                # stock can reach the 100 ceiling (was capped ~69 before).
                # All gated — only fire when inputs are meaningful (not zero).
                # Net cash position (cash > total debt = very defensive)
                _cash_ss = _sf(stock.get("cash", 0), 0)
                _debt_ss = _sf(stock.get("total_debt", 0), 0)
                if _cash_ss > 0 and _cash_ss > _debt_ss: _ss += 6
                # Strong interest coverage (can service debt easily)
                _ic_ss = _sf(stock.get("int_coverage", 0), 0)
                if   _ic_ss > 10: _ss += 5
                elif _ic_ss > 5:  _ss += 2
                # Low ND/EBITDA (deleveraging quickly / negligible debt load)
                _nde_ss = _sf(stock.get("nd_ebitda", 0), 0)
                if _nde_ss != 0 and _nde_ss < 1.0: _ss += 5
                # Piotroski quality floor — high F-Score correlates with safety
                _pio_ss = _sf(stock.get("piotroski_f", 0), 0)
                if   _pio_ss >= 7: _ss += 6
                elif _pio_ss >= 5: _ss += 3
                # Anti-trigger guard clean — Altman/Beneish not flagging risk
                if not stock.get("spike_suppressed", False): _ss += 5
                stock["safety_score"] = max(0, min(100, round(_ss, 1)))

            # ── Sentiment score from smart money / FII trend ─────────────────
            if not stock.get("sentiment_score"):
                # Session 15: derive fii_3q_trend INLINE before reading it.
                # Previously this derivation happened ~250 lines later (C2 block)
                # so sentiment_score always saw "NEUTRAL" — the +10 "FII up"
                # branch was unreachable. ownership_tracker also returns
                # "NEUTRAL" by default because only 1 historical quarter is
                # passed, so fii_qoq is the reliable signal.
                if not stock.get("fii_3q_trend") or stock.get("fii_3q_trend") == "NEUTRAL":
                    _fq_inline = stock.get("fii_qoq", 0)
                    try:
                        _fq_v = float(str(_fq_inline).replace("—","0") or 0)
                        if   _fq_v > 1.0:  stock["fii_3q_trend"] = "UP"
                        elif _fq_v < -1.0: stock["fii_3q_trend"] = "DOWN"
                        else:              stock["fii_3q_trend"] = "NEUTRAL"
                    except (ValueError, TypeError):
                        stock["fii_3q_trend"] = "NEUTRAL"

                _sent = 50.0
                _fii_t = str(stock.get("fii_3q_trend", "NEUTRAL"))
                _sm    = str(stock.get("smart_money_sentiment", "NEUTRAL"))
                _ins   = str(stock.get("insider_buy_alert", "NO"))
                if _fii_t == "UP":              _sent += 10
                if _sm == "ACCUMULATION":       _sent += 10
                if _ins == "YES":               _sent += 8
                if _fii_t == "DOWN":            _sent -= 10

                # Session 16: additional sentiment branches so a stock with
                # broadly bullish flow can reach the 100 ceiling (was 78).
                # Each branch gated on real data — fires only when meaningful.
                # Promoter QoQ buying (insider signal — promoters voting with wallet)
                try:
                    _pq_sent = float(str(stock.get("promoter_qoq", 0)).replace("—","0") or 0)
                except (ValueError, TypeError):
                    _pq_sent = 0
                if   _pq_sent >  0.5:  _sent += 5
                elif _pq_sent < -0.5:  _sent -= 5
                # DII QoQ — domestic institutional accumulation
                try:
                    _dq_sent = float(str(stock.get("dii_qoq", 0)).replace("—","0") or 0)
                except (ValueError, TypeError):
                    _dq_sent = 0
                if   _dq_sent >  0.5:  _sent += 6
                elif _dq_sent >  0.3:  _sent += 4
                elif _dq_sent < -0.3:  _sent -= 3
                # News sentiment — set in Section 5A.6 by analysis/news_sentiment.py
                # (left NEUTRAL when the LLM is not configured or in shadow mode)
                _news_sent = str(stock.get("news_sentiment", "NEUTRAL") or "NEUTRAL").upper()
                if   _news_sent == "POSITIVE": _sent += 4
                elif _news_sent == "NEGATIVE": _sent -= 5
                # High delivery % — sustained institutional order flow
                _del_sent = _sf(stock.get("delivery_pct", 0), 0)
                if   _del_sent > 70: _sent += 4
                elif _del_sent > 60: _sent += 2
                elif 0 < _del_sent < 30: _sent -= 3
                # Pledge direction — ownership quality trend
                _pdir = str(stock.get("pledge_direction", "—") or "—").upper()
                if   "FALL" in _pdir:  _sent += 3
                elif "RIS"  in _pdir:  _sent -= 5

                stock["sentiment_score"] = max(0, min(100, round(_sent, 1)))

            # Section 3I: Early Entry Score — computed here after vol_ratio + technicals are populated
            try:
                from analysis.early_detection_engine import EarlyDetectionEngine
                _ede   = EarlyDetectionEngine()
                _early = _ede.calculate_early_score(stock, {})
                _escore = _early.get("total_score", 0)
                _esigs  = list(_early.get("active_signals", []))

                _vol_r  = _sf(stock.get("vol_ratio", 1.0), 1.0)
                _rsi_e  = _sf(stock.get("rsi", 50), 50)
                _4w_e   = _sf(stock.get("4w_chg", 0), 0)
                _2w_e   = _sf(stock.get("2w_chg", 0), 0)
                _st_e   = str(stock.get("supertrend", "NEUTRAL"))
                _macd_e = str(stock.get("macd_signal", "NEUTRAL"))
                _etag   = str(stock.get("exchange_tag", ""))

                _del_e  = _sf(stock.get("delivery_pct", 0), 0)
                _mos_e  = _sf(stock.get("mos_pct", stock.get("upside", 0)), 0)
                _verd_e = str(stock.get("verdict", ""))
                _score_e= _sf(stock.get("composite_score", 0), 0)
                _cmp_e  = _sf(stock.get("close", 0), 0)
                _h52_e  = _sf(stock.get("high_52w", 0), 0)

                # Signal: Vol Surge + RSI Accumulation (15 pts)
                if _vol_r >= 1.8 and 50 < _rsi_e <= 72:
                    _escore += 15
                    _esigs.append("VOL SURGE + RSI ACCUMULATION")

                # Signal: Momentum (10 pts) — relaxed: 2w > 2% (was: 2w>1.5 AND 4w<2w)
                if _2w_e > 2.0:
                    _escore += 10
                    _esigs.append("MOMENTUM BUILDING")

                # Signal: Trend Confluence (12 pts)
                if _st_e == "BUY" and _macd_e == "BUY":
                    _escore += 12
                    _esigs.append("TREND CONFLUENCE")

                # Signal: Institutional Footprint (10 pts)
                if _del_e >= 70 and _vol_r >= 2.0:
                    _escore += 10
                    _esigs.append("INSTITUTIONAL FOOTPRINT")

                # Signal: Dual-Listed Discovery (8 pts)
                if _etag == "DUAL_LISTED" and _vol_r >= 1.5:
                    _escore += 8
                    _esigs.append("DUAL-LISTED DISCOVERY")

                # Signal: Value + Verdict (10 pts / 5 pts)
                if _mos_e > 25 and _verd_e == "BUY":
                    _escore += 10
                    _esigs.append("DEEP VALUE + BUY")
                elif _mos_e > 10 and _verd_e in ("BUY", "WATCHLIST"):
                    _escore += 5
                    _esigs.append("VALUE OPPORTUNITY")

                # Signal: 52W Breakout (10 pts) — CMP within 5% of 52W High + vol + uptrend
                # Stock breaking multi-month resistance with institutional backing
                if _h52_e > 0 and _cmp_e > 0:
                    _dist_pct = (_h52_e - _cmp_e) / _h52_e * 100
                    if _dist_pct <= 5.0 and _vol_r > 2.0 and _st_e == "BUY":
                        _escore += 10
                        _esigs.append("52W BREAKOUT")

                # Signal: Score + Technical Convergence (8 pts)
                # Strong fundamentals (score>=70) meeting technical confirmation
                if _score_e >= 70 and _rsi_e > 60 and _st_e == "BUY":
                    _escore += 8
                    _esigs.append("SCORE CONVERGENCE")

                # Signal: FII/Promoter Accumulation (8 pts each — paid QoQ data)
                _fii_e = stock.get("fii_qoq", 0)
                try:
                    if float(str(_fii_e).replace("—","0") or 0) > 1.0:
                        _escore += 8
                        _esigs.append("FII ACCUMULATION")
                except (ValueError, TypeError):
                    pass
                _pro_e = stock.get("promoter_qoq", 0)
                try:
                    if float(str(_pro_e).replace("—","0") or 0) > 1.0:
                        _escore += 8
                        _esigs.append("PROMOTER ACCUMULATION")
                except (ValueError, TypeError):
                    pass

                _escore = min(100, _escore)
                stock["early_entry_score"] = _escore
                # Badge threshold 50 (was 70) — consistent with Gold sheet + bonus threshold.
                # Label thresholds adjusted: EARLY MOVER>=50, AHEAD OF CONSENSUS>=35.
                # Max achievable EE with free data is ~55 (no FII/Promoter QoQ).
                stock["early_mover_badge"] = "EARLY MOVER" if _escore >= 50 else ""
                stock["early_label"] = (
                    "EARLY MOVER — Act before the crowd" if _escore >= 50 else
                    "AHEAD OF CONSENSUS" if _escore >= 35 else "EMERGING"
                )
                if _esigs:
                    stock["early_signals"] = " | ".join(_esigs)
            except Exception as _ee:
                stock.setdefault("early_entry_score", 0)
                stock.setdefault("early_mover_badge", "")
                stock.setdefault("early_label", "EMERGING")

            # ── F-Score second pass (definitive) ─────────────────────────────
            # The first pass (inside `if sym in _fm_map`) reads raw FM tuple
            # values which may be 0 if the DB column was NULL for that stock.
            # This second pass runs AFTER all stock fields are fully set
            # (roa, fcf, debt_equity, current_ratio, gross_margin, roe, cash etc.)
            # so it always has the complete picture.
            # Only overwrites if the first pass left "—" (i.e. fallback ran).
            if stock.get("piotroski_f") in ("—", None, "", 0):
                try:
                    def _pfv(k, d=0.0):
                        v = stock.get(k, d)
                        if v in ("—", None, ""): return d
                        try: return float(v)
                        except: return d
                    _p1 = _pfv("roa",            0) > 0
                    _p2 = _pfv("fcf",            0) > 0
                    _p3 = _pfv("pat_yoy",        0) > 0
                    _p4 = _pfv("de_ratio_num",   _pfv("debt_equity", 99)) < 1.0
                    _p5 = _pfv("current_ratio",  0) > 1.0
                    _p6 = _pfv("gross_margin",   0) > 15
                    _p7 = _pfv("rev_yoy",        0) > 0
                    _p8 = _pfv("roe_num",        0) > 10
                    _p9 = _pfv("cash",           0) > 0
                    # Count how many fields are genuinely available
                    _p_data = sum(1 for v in [
                        _pfv("roa",0), _pfv("fcf",0),
                        _pfv("de_ratio_num", _pfv("debt_equity",0)),
                        _pfv("gross_margin",0), _pfv("roe_num",0)
                    ] if v != 0)
                    if _p_data >= 2:   # lower threshold — at least roa+gm or fcf+roe
                        stock["piotroski_f"] = sum([_p1,_p2,_p3,_p4,_p5,_p6,_p7,_p8,_p9])
                except Exception:
                    pass

            # ── BS Health re-evaluation with FM-enriched data ──────────────
            # First pass (L465) had no FM data → always HEALTHY
            # Re-run now that debt_equity, CR, FCF, total_debt, cash are populated
            try:
                # v17.26: "—" used to raise here, so the re-check was skipped
                _de_re   = _fig.num(stock.get("debt_equity")) or 0
                _cr_re   = float(str(stock.get("current_ratio", 0) or 0).replace("—","0") or 0)
                _fcf_re  = float(str(stock.get("fcf",  0) or 0).replace("—","0") or 0)
                _td_re   = float(str(stock.get("total_debt", 0) or 0).replace("—","0") or 0)
                _cash_re = float(str(stock.get("cash",  stock.get("cash_cr", 0)) or 0).replace("—","0") or 0)
                _roe_re  = float(str(stock.get("roe_num", stock.get("roe", 0)) or 0).replace("—","0") or 0)
                _pledge  = float(str(stock.get("pledge_pct", 0) or 0).replace("—","0") or 0)

                _flags_re = []
                _status_re = "HEALTHY"

                # Positive flags
                if _td_re > 0 and _cash_re >= _td_re:
                    _flags_re.append(f"NET CASH COMPANY (Cash ₹{int(_cash_re)}Cr > Debt ₹{int(_td_re)}Cr)")
                elif _td_re == 0 and _cash_re > 0:
                    _flags_re.append(f"ZERO DEBT | Cash ₹{int(_cash_re)}Cr")

                # Warning flags
                if _de_re > 2.0:
                    _flags_re.append(f"HIGH D/E {round(_de_re,1)}x")
                    _status_re = "WATCH"
                if 0 < _cr_re < 1.0:
                    _flags_re.append(f"LOW LIQUIDITY CR={round(_cr_re,2)}")
                    _status_re = "WATCH"
                if _fcf_re < 0:
                    _flags_re.append("NEGATIVE FCF")
                    _status_re = "WATCH"
                if _td_re > 0 and _cash_re > 0 and (_cash_re / _td_re) < 0.1:
                    _flags_re.append(f"LOW CASH COVER {round(_cash_re/_td_re,2)}x")
                    _status_re = "WATCH"
                if _pledge > 20:
                    _flags_re.append(f"HIGH PLEDGE {round(_pledge,1)}%")
                    _status_re = "ALERT"

                # Alert flags
                if _de_re > 3.0:
                    _status_re = "ALERT"
                if _roe_re > 0 and _de_re > 2.0 and _fcf_re < 0:
                    _flags_re.append("LEVERAGED + NEGATIVE FCF")
                    _status_re = "ALERT"

                # Only update if we have real data and found something meaningful
                if _flags_re:
                    stock["bs_status"] = _status_re
                    stock["bs_flags"]  = " | ".join(_flags_re)
                elif any(v > 0 for v in [_de_re, _cash_re, _td_re, _roe_re]):
                    # We have real data and no flags — genuinely healthy
                    _note = []
                    if _td_re == 0: _note.append("Debt-free")
                    if _cash_re > 0: _note.append(f"Cash ₹{int(_cash_re)}Cr")
                    if _de_re > 0: _note.append(f"D/E {round(_de_re,2)}x")
                    if _roe_re > 0: _note.append(f"ROE {round(_roe_re,1)}%")
                    stock["bs_status"] = "HEALTHY"
                    stock["bs_flags"]  = " | ".join(_note) if _note else "No red flags detected"
            except Exception:
                pass   # keep existing bs_status/bs_flags from first pass

            # Composite score + verdict
            # NOTE (audit 28-Dec-2026): spike_count is computed further down, so
            # the +2..+10 spike bonus inside this call has never been added, and
            # the early-entry "DEEP VALUE + BUY" / "VALUE OPPORTUNITY" points above
            # never fire (verdict not set yet). Left off on purpose: switching them
            # on raises scores with no evidence that it picks better stocks.
            score_result = scoring.calculate_composite_score(stock)
            stock.update(score_result)

            # ── Session 21 EE polish pass: Score Convergence (+8) ────────────
            # The inline EE scorer runs BEFORE composite_score is computed,
            # so "Score Convergence" (requires score>=70) never fires in the
            # main pass. Apply it here now that composite is known. Ceiling
            # remains 100; we don't double-count if convergence already
            # present in signals list (defensive).
            _ee_now = int(stock.get("early_entry_score", 0) or 0)
            _score_final = _sf(stock.get("composite_score", 0), 0)
            _rsi_final   = _sf(stock.get("rsi", 50), 50)
            _st_final    = str(stock.get("supertrend", "NEUTRAL"))
            _sigs_str    = str(stock.get("early_signals", ""))
            if (_score_final >= 70 and _rsi_final > 60 and _st_final == "BUY"
                    and "SCORE CONVERGENCE" not in _sigs_str):
                _ee_now = min(100, _ee_now + 8)
                stock["early_entry_score"] = _ee_now
                # Preserve signal label in early_signals (merge with existing)
                _cur_sigs = [s.strip() for s in _sigs_str.split("|")
                             if s.strip() and s.strip() != "—"]
                if "SCORE CONVERGENCE" not in _cur_sigs:
                    _cur_sigs.insert(0, "SCORE CONVERGENCE")
                stock["early_signals"] = " | ".join(_cur_sigs) if _cur_sigs else "—"
                # Refresh badge/label in case score crossed the 50 threshold
                stock["early_mover_badge"] = "EARLY MOVER" if _ee_now >= 50 else stock.get("early_mover_badge","")
                if _ee_now >= 50:
                    stock["early_label"] = "EARLY MOVER — Act before the crowd"
                elif _ee_now >= 35:
                    stock["early_label"] = "AHEAD OF CONSENSUS"
                # v13.x fix: Quick Pick (stock["label"]) was already assigned by
                # ScoringEngine.calculate_composite_score() above using the
                # PRE-bonus EE. The +8 bump can move EE across the 60 / 70
                # archetype thresholds (e.g. 65→73 flips WATCHLIST→EARLY MOVER;
                # 55→63 flips DEEP VALUE→DEEP VALUE EARLY MOVER). Re-run the
                # exact same private rule so the displayed Quick Pick matches
                # the EE shown in the same row. Defensive: scoring instance,
                # method, and signature are unchanged from the first call.
                stock["label"] = scoring._assign_quick_pick(stock, _score_final)

            # ── Derive ghost keys for Storm/Sentiment/EDE before scoring ──────
            # These keys are READ by scoring_engine but were never populated,
            # causing storm/sentiment scores to always be near baseline.
            # Derived from data already available in the stock dict.

            # C1a: fcf_positive_4q — True if FCF > 0
            _fcf_ghost = _sf(stock.get("fcf", 0), 0)
            stock["fcf_positive_4q"] = bool(_fcf_ghost > 0)

            # C1b: promoter_q_increase — True if promoter holding rose QoQ
            _proq_ghost = stock.get("promoter_qoq", 0)
            try:
                stock["promoter_q_increase"] = float(
                    str(_proq_ghost).replace("—","0") or 0) > 0.3
            except (ValueError, TypeError):
                stock["promoter_q_increase"] = False

            # C1c: fii_buy_3q — True if FII holding rose QoQ
            _fiiq_ghost = stock.get("fii_qoq", 0)
            try:
                stock["fii_buy_3q"] = float(
                    str(_fiiq_ghost).replace("—","0") or 0) > 0.3
            except (ValueError, TypeError):
                stock["fii_buy_3q"] = False

            # C1d: rev_growth_yoy — revenue YoY growth %
            stock["rev_growth_yoy"] = _sf(
                stock.get("rev_yoy", stock.get("revenue_growth", 0)), 0)

            # C2: fii_3q_trend — derive from fii_qoq for sentiment score
            if not stock.get("fii_3q_trend") or stock.get("fii_3q_trend") == "NEUTRAL":
                _fii_q_sent = stock.get("fii_qoq", 0)
                try:
                    _fq = float(str(_fii_q_sent).replace("—","0") or 0)
                    if   _fq > 1.0:  stock["fii_3q_trend"] = "UP"
                    elif _fq < -1.0: stock["fii_3q_trend"] = "DOWN"
                    else:            stock["fii_3q_trend"] = "NEUTRAL"
                except (ValueError, TypeError):
                    stock["fii_3q_trend"] = "NEUTRAL"

            # C3: promoter_buying_30d — for Early Detection Engine
            try:
                _pq_ede = float(str(stock.get("promoter_qoq",0)).replace("—","0") or 0)
                stock["promoter_buying_30d"] = bool(_pq_ede > 0.5)
            except (ValueError, TypeError):
                stock["promoter_buying_30d"] = False

            # C4: de_ratio — normalise key for scoring_engine.py
            # scoring_engine reads 'de_ratio' but master_funnel stores
            # the value as 'de_ratio_num' / 'debt_equity'. Bridge both.
            stock['de_ratio'] = _sf(
                stock.get('de_ratio_num',
                stock.get('debt_equity', 1.0)), 1.0)

            # Storm score
            storm = scoring.calculate_storm_score(stock, market_vix=12.0,
                                                   market_off_peak=3.0)
            if storm:
                stock.update(storm)
            else:
                stock.setdefault("storm_score", 0)
                stock.setdefault("storm_label", "N/A")

            # ── Risk Level: computed AFTER BS status and de_ratio_num are set ───
            _cap_tr    = str(stock.get("cap_category", "")).upper()
            _beta_tr   = _sf(stock.get("beta", 1.0), 1.0)
            _de_tr     = _sf(stock.get("de_ratio_num", stock.get("debt_equity", 1.0)), 1.0)   # not known → never "low debt"
            _bs_tr     = str(stock.get("bs_status", "HEALTHY"))
            _pledge_tr = _sf(stock.get("pledge_pct", 0), 0)
            _is_large  = "LARGE" in _cap_tr
            _is_small  = "SMALL" in _cap_tr or "MICRO" in _cap_tr
            if _bs_tr == "ALERT" or _pledge_tr > 20 or (_de_tr > 2.5 and _is_small):
                stock["risk_level"] = "HIGH"
            elif _is_large and _de_tr < 0.5 and _beta_tr < 0.9:
                stock["risk_level"] = "LOW"
            elif _is_large and _de_tr < 1.0 and _beta_tr < 1.2:
                stock["risk_level"] = "LOW"
            elif _is_small or _de_tr > 1.5 or _beta_tr > 1.5:
                stock["risk_level"] = "HIGH"
            else:
                stock["risk_level"] = "MEDIUM"

            # Spike Score — call SpikeScreener with correct key mappings
            try:
                from analysis.spike_screener import SpikeScreener
                _spiker = SpikeScreener()
                # SpikeScreener uses 'vol_spike_50d' — map from our 'vol_ratio'
                _spike_input = dict(stock)
                _spike_input['vol_spike_50d'] = _sf(stock.get('vol_ratio', 1.0), 1.0)
                _spike_result = _spiker.calculate_spike_score(_spike_input, {})
                stock["spike_count"] = _spike_result.get("score", 0)
                stock["spike_score"] = _spike_result.get("score", 0)
                _spike_tags = _spike_result.get("tags", [])
                if _spike_tags:
                    stock["spike_triggers"] = " | ".join(_spike_tags)

                # Session 15: enforce Section 3H anti-trigger guard on displayed
                # spike_count. Previously a pledge>20 / Altman / Beneish failure
                # set spike_suppressed=True (which cost −10 via risk_flag_active)
                # but the Excel cell still showed the raw 4-6 spike count — the
                # tooltip's "Suppressed to 0 if ..." was silently broken.
                # Session 18: don't add a [SUPPRESSED] prefix to the Early
                # Signals column — when triggers are suppressed, simply clear
                # them (cleaner UX; guard_reasons column still explains why).
                if stock.get("spike_suppressed"):
                    stock["spike_count"] = 0
                    stock["spike_score"] = 0
                    stock["spike_triggers"] = ""
            except Exception as _esp:
                stock.setdefault("spike_count", 0)
                stock.setdefault("spike_score", 0)
            # ── Time Horizon: computed AFTER verdict+score+spike are all set ────
            _verd_tr  = str(stock.get("verdict", "WATCHLIST"))
            _spike_tr = int(stock.get("spike_count", stock.get("spike_count", 0)) or 0)
            _st_tr    = str(stock.get("supertrend",  "NEUTRAL")).upper()
            _macd_tr  = str(stock.get("macd_signal", "NEUTRAL")).upper()
            _score_tr = _sf(stock.get("composite_score", 0), 0)
            if _verd_tr == "BUY" and _spike_tr >= 2:
                stock["horizon"] = "SHORT TERM"
            elif _verd_tr == "BUY" and "BUY" in _st_tr and "BUY" in _macd_tr:
                stock["horizon"] = "POSITIONAL"
            elif _verd_tr == "BUY" and _score_tr >= 68:
                stock["horizon"] = "POSITIONAL"
            elif _verd_tr == "BUY":
                stock["horizon"] = "LONG TERM"
            elif _verd_tr == "WATCHLIST":
                stock["horizon"] = "POSITIONAL"
            else:
                stock["horizon"] = "LONG TERM"


            # Vol ratio (use DB-enriched value if already set, else calculate)
            if not stock.get("vol_ratio"):
                from database.data_bridge import get_20d_avg_vol
                avg_vol = get_20d_avg_vol(str(stock.get("symbol", "") or ""))
                curr_vol = _sf(stock.get("volume", 0), 0)
                stock["vol_ratio"] = round(curr_vol / avg_vol, 2) if avg_vol > 0 else 1.0
                stock["days_since_analysis"] = 0  # prevent O5 firing for all stocks

            # Smart money signals — use available shareholding + technical data
            if not stock.get("smart_money_signals"):
                signals = []
                if str(stock.get("smart_money_sentiment","NEUTRAL")) == "ACCUMULATION":
                    signals.append("INST ACCUMULATION")
                if str(stock.get("insider_buy_alert","NO")) == "YES":
                    signals.append("INSIDER BUYING")
                _fii_q = stock.get("fii_qoq", 0)
                try:
                    if float(str(_fii_q).replace("—","0") or 0) > 0.5:
                        signals.append("FII INCREASING")
                except (ValueError, TypeError):
                    pass
                _pro_q = stock.get("promoter_qoq", 0)
                try:
                    if float(str(_pro_q).replace("—","0") or 0) > 0.5:
                        signals.append("PROMOTER BUYING")
                except (ValueError, TypeError):
                    pass
                _del_sm = _sf(stock.get("delivery_pct", 0), 0)
                _vol_sm = _sf(stock.get("vol_ratio", 1.0), 1.0)
                _rsi_sm = _sf(stock.get("rsi", 50), 50)
                if _del_sm >= 70 and _vol_sm >= 2.0:
                    signals.append("HIGH DELIVERY BUYING")
                if 45 < _rsi_sm <= 60 and _vol_sm >= 1.5 and "HIGH DELIVERY BUYING" not in signals:
                    signals.append("RSI ACCUMULATION ZONE")
                stock["smart_money_signals"] = " | ".join(signals) if signals else "NEUTRAL"

            # MoS label
            mos = _sf(stock.get("mos_pct", 0), 0)
            if   mos > 40:  stock["mos_label"] = "EXCEPTIONAL"
            elif mos > 25:  stock["mos_label"] = "STRONG"
            elif mos > 10:  stock["mos_label"] = "ADEQUATE"
            elif mos > 0:   stock["mos_label"] = "THIN"
            elif mos > -15: stock["mos_label"] = "SLIGHT PREMIUM"
            else:           stock["mos_label"] = "SIGNIFICANT PREMIUM"
            # v12.5: preserve the cfv_capped marker (set by FV engine when
            # CFV hit the 3× CMP cap) — append `*` so users can tell a
            # 200 % MoS value-play apart from a clipped model output.
            if stock.get("cfv_capped"):
                stock["mos_label"] = stock["mos_label"] + "*"
            # v12.6 (#4): append `†` when the FV engine fired fewer than
            # MIN_MODELS valuation lenses (n_models < 3). The CFV value
            # is still shown but the user is alerted that the FV evidence
            # is thin — and the engine has already zeroed score_adjustment
            # so the composite score doesn't get a false-confidence bonus.
            if stock.get("cfv_thin_models"):
                stock["mos_label"] = stock["mos_label"] + "†"

            # Chart Pattern — simple candle pattern from OHLC (no external data needed)
            if not stock.get("chart_pattern") or stock.get("chart_pattern") == "—":
                _o = _sf(stock.get("open", 0), 0)
                _h = _sf(stock.get("high", 0), 0)
                _l = _sf(stock.get("low", 0), 0)
                _c = _sf(stock.get("close", 0), 0)
                _pc = _sf(stock.get("prev_close", 0), 0)
                # Session 21 bug fix: previously, if OHLC data was missing OR
                # the stock hit upper/lower circuit (H==L), chart_pattern stayed
                # None → cell rendered as blank in Excel (user-reported for
                # SOMATEX, which hit 9.99% upper circuit). Now we set a
                # meaningful fallback label in every branch.
                _assigned = False
                if _o > 0 and _h > 0 and _l > 0 and _c > 0:
                    _body  = abs(_c - _o)
                    _range = _h - _l
                    _upper = _h - max(_o, _c)
                    _lower = min(_o, _c) - _l
                    if _range > 0:
                        if _body / _range < 0.1:
                            stock["chart_pattern"] = "DOJI"
                        elif _upper > _body * 2 and _lower < _body * 0.5:
                            stock["chart_pattern"] = "SHOOTING STAR" if _c < _o else "HAMMER"
                        elif _lower > _body * 2 and _upper < _body * 0.5:
                            stock["chart_pattern"] = "HAMMER" if _c > _o else "HANGING MAN"
                        elif _c > _o and _pc > 0 and _c > _pc * 1.01:
                            stock["chart_pattern"] = "BULLISH CANDLE"
                        elif _c < _o and _pc > 0 and _c < _pc * 0.99:
                            stock["chart_pattern"] = "BEARISH CANDLE"
                        else:
                            stock["chart_pattern"] = "NEUTRAL"
                        _assigned = True
                    else:
                        # H == L: stock hit circuit (upper or lower), or only
                        # one trade. Use day-change direction as fallback.
                        if _pc > 0:
                            _chg = (_c - _pc) / _pc * 100
                            if _chg >= 4.5:
                                stock["chart_pattern"] = "UPPER CIRCUIT"
                            elif _chg <= -4.5:
                                stock["chart_pattern"] = "LOWER CIRCUIT"
                            elif _chg > 0:
                                stock["chart_pattern"] = "BULLISH CANDLE"
                            elif _chg < 0:
                                stock["chart_pattern"] = "BEARISH CANDLE"
                            else:
                                stock["chart_pattern"] = "NEUTRAL"
                        else:
                            stock["chart_pattern"] = "NEUTRAL"
                        _assigned = True
                if not _assigned:
                    # OHLC incomplete (rare — stock with only close price)
                    stock["chart_pattern"] = "—"

            # Key-name fixes + derived fields
            if "earn_yield" in stock and not stock.get("earnings_yield"):
                stock["earnings_yield"] = stock["earn_yield"]
            if not stock.get("total_debt") and stock.get("total_debt_cr"):
                stock["total_debt"] = stock["total_debt_cr"]
            if stock.get("bs_flags") and not stock.get("bs_output"):
                stock["bs_output"] = stock["bs_flags"]

            # Earnings yield from EPS/CMP if not already set from DB
            if not stock.get("earnings_yield") or stock.get("earnings_yield") == "—":
                _eps2 = _sf(stock.get("eps", 0), 0)
                _cmp2 = _sf(stock.get("close", 0), 0)
                if _eps2 > 0 and _cmp2 > 0:
                    stock["earnings_yield"] = round(_eps2 / _cmp2 * 100, 2)
                    stock["earn_yield"]     = stock["earnings_yield"]

            # P/E cross-check: if pe is from DB use it, else derive from EPS/CMP
            # Session 27: Loss-making stocks (negative EPS) now display their
            # actual negative P/E instead of 0. User preference: a P/E of −8.2
            # communicates the severity of losses (CMP ₹1000 / EPS ₹−122 means
            # the market cap is 8.2× annual losses) whereas "—" or 0 hides that
            # signal. Only true zero-EPS (eps == 0 exactly, division undefined)
            # falls back to "—". Previous versions:
            #   pre-S27: only computed when EPS > 0 (left at 0 for neg-EPS)
            #   S27 v1:  set "—" for all EPS ≤ 0 (hid useful negative signal)
            # v10.16: also apply |PE| > 500 → "—" threshold to the fallback
            # derivation (EPS ≈ 0 produces |PE| > 500 = arithmetic noise).
            if not stock.get("pe") or stock.get("pe") == "—":
                _eps3 = _sf(stock.get("eps", 0), 0)
                _cmp3 = _sf(stock.get("close", 0), 0)
                if _cmp3 > 0:
                    if _eps3 != 0:
                        # Positive OR negative EPS — compute signed P/E
                        _pe_fb = round(_cmp3 / _eps3, 2)
                        # v10.16 display threshold — tiny-EPS noise filter
                        stock["pe"] = _pe_fb if abs(_pe_fb) < 500 else "—"
                    else:
                        # EPS exactly zero — ratio genuinely undefined
                        stock["pe"] = "—"

            # OB/Bill — set to "—" explicitly (no source, not 0)
            if not stock.get("ob_bill_ratio") or stock.get("ob_bill_ratio") == 0:
                stock["ob_bill_ratio"] = "—"

            # L1 fields — set to "—" (no source in free data)
            for _k in ["l1_wins", "l1_value", "pipeline_vis", "new_market_entry"]:
                stock.setdefault(_k, "—")

            # BS flags to note
            if not stock.get("bs_output") or stock.get("bs_output") == "":
                stock["bs_output"] = f"BS: {stock.get('bs_status','HEALTHY')} — No red flags detected"

            # Price targets from CMP + multi-factor analysis (v14.6).
            # ────────────────────────────────────────────────────────────────
            # Pre-v14.6: SL/T fixed at -7%/+12.5% regardless of stock. User
            # raised concern after seeing positions stop out on routine -7%
            # moves that are normal for mid/small caps with 3-5% daily ATR.
            #
            # v14.6: SL derived from ATR-14 (volatility), cap_category
            # (fallback when ATR missing), time_horizon (SHORT/POSITIONAL/LONG),
            # sector tier and nearest volume-confirmed support level.
            # v17.8.1: the Target is regime multiplier × SL (1.3/1.5/1.8);
            # CFV upside no longer sets it. See _compute_sl_t_v14_6().
            #
            # Existing positions in gold_recommendations table keep their
            # original SL/T (frozen at log time — preserves outcome tracking).
            # Change is forward-looking only: new picks from this run onward
            # get the multi-factor levels.
            cmp = _sf(stock.get("close", 0), 0)
            cfv = _sf(stock.get("cfv", 0))
            if cmp > 0:
                _atr_14    = _sf(stock.get("atr_14", 0), 0)
                _cap_cat   = str(stock.get("cap_category", "MID") or "MID").upper()
                _sector    = str(stock.get("sector", "") or "")
                # v17.0.1 CRITICAL KEY-NAME FIX:
                # The stock dict stores the horizon under the key "horizon"
                # (set at master_funnel.py:3169 → stock["horizon"] = "SHORT TERM").
                # This line previously read "time_horizon", a key that is NEVER
                # set on the stock dict at this point, so it silently fell back
                # to the "POSITIONAL" default for EVERY stock.
                #
                # Consequence of the old bug (present since v14.6):
                #   • _V14_6_HORIZON_SL_MULT always used 3.5 (POSITIONAL),
                #     never 2.5 for SHORT TERM → short-term stops far too wide
                #   • the horizon T1 cap (dropped in v17.8.1) always used 20.0,
                #     never 10.0 → short-term T1 targets unreachable in 30 days
                #   • v17.0 Fix 4 (7% SHORT TERM SL cap) never fired
                # Read "horizon" first, keep "time_horizon" as a fallback so
                # any caller that does supply the longer key still works.
                _horizon   = str(stock.get("horizon")
                                 or stock.get("time_horizon")
                                 or "POSITIONAL")
                _support1  = _sf(stock.get("support_1", 0), 0) or None
                # v14.7: baseline ATR % for regime detection
                _baseline  = _sf(stock.get("atr_baseline_60d", 0), 0)
                _baseline_pct = (_baseline / cmp * 100) if (_baseline > 0 and cmp > 0) else None
                # v14.7: vol_ratio for volume-confirmed support
                _vol_r = _sf(stock.get("vol_ratio", 0), 0) or None
                # v15.0: days until next earnings (when available).
                # NOTE: As of v15.0 release, no earnings-date fetcher is wired in.
                # The infrastructure to USE this value is fully implemented (the
                # helper widens SL when 0 ≤ days_to_earnings ≤ 5, schema has the
                # next_earnings_date column, the logic is unit-tested). To
                # activate, populate stock["days_to_earnings"] from a reliable
                # source (NSE corporate actions feed, paid earnings calendar
                # API, or manual CSV). yfinance was evaluated but its earnings
                # data is unreliable for Indian stocks — deferred to avoid
                # shipping false signals.
                _days_to_earn = stock.get("days_to_earnings")
                if _days_to_earn in (None, "", "—"):
                    _days_to_earn = None
                else:
                    try:
                        _days_to_earn = int(_days_to_earn)
                    except (ValueError, TypeError):
                        _days_to_earn = None
                _entry_lo  = round(cmp * 0.98, 1)
                _entry_hi  = round(cmp * 1.01, 1)
                _r = _compute_sl_t_v14_6(cmp, _atr_14, cfv, _cap_cat, _sector,
                                         _horizon, _support1,
                                         baseline_atr_pct=_baseline_pct,
                                         vol_ratio=_vol_r,
                                         days_to_earnings=_days_to_earn)
                stock.setdefault("stop_loss",   _r["stop_loss"])
                stock.setdefault("entry_range", f"{_entry_lo}–{_entry_hi}")
                stock.setdefault("t1", _r["t1"])
                stock.setdefault("t2", _r["t2"])
                stock.setdefault("t3", _r["t3"])
                # v15.0: also surface regime / atr / earnings flags for tracking
                stock.setdefault("regime_at_rec", _r.get("regime", "neutral"))
                stock.setdefault("atr_at_rec", _r.get("atr_pct", 0))
                stock.setdefault("original_stop_loss", _r["stop_loss"])
                # v15.5: wire risk-parity (institutional volatility-adjusted)
                # position sizing. Uses |SL_pct| + cap_category + current OPEN
                # positions' sector exposure. Helper is read-only (queries
                # gold_recommendations + gold_outcomes via _load_open_positions)
                # — falls back to FALLBACK_ALLOCATION_PCT if SL unavailable.
                # See risk/correlation_aware_sizing.py for institutional rationale.
                try:
                    from risk.correlation_aware_sizing import compute_for_stock_dict
                    _sl_pct_abs = abs(float(_r.get("sl_pct", 0) or 0))
                    _alloc_pct, _alloc_why = compute_for_stock_dict(
                        stock, sl_pct=_sl_pct_abs
                    )
                    stock.setdefault("suggested_alloc_pct", _alloc_pct)
                    stock.setdefault("alloc_rationale", _alloc_why)
                except Exception as _ras_err:
                    # Defense in depth: any failure in sizing helper must NOT
                    # break the recommendation logging. Fallback to "—" so
                    # Excel shows blank, pipeline continues.
                    stock.setdefault("suggested_alloc_pct", "—")
                    stock.setdefault("alloc_rationale", "—")
            else:
                for k in ["t1","t2","t3","stop_loss","entry_range"]:
                    stock.setdefault(k, "—")
                # v15.5: when SL/T not computed (e.g. ATR missing), alloc
                # also shows "—" for consistency.
                stock.setdefault("suggested_alloc_pct", "—")
                stock.setdefault("alloc_rationale", "—")

            # early_signals — combine spike triggers + EE-scorer labels + mover badge
            # Session 20: previously this block overwrote stock["early_signals"],
            # wiping the inline EE signal labels (VOL SURGE + RSI ACCUMULATION,
            # TREND CONFLUENCE, INSTITUTIONAL FOOTPRINT, DEEP VALUE + BUY, etc.)
            # that the EE scorer had written at ~line 1775. Those labels are what
            # explain the EE score — without them the user sees "EE=55" with no
            # visible reason. Fix: preserve prior early_signals content and MERGE
            # spike triggers + badge/label on top (de-duplicated).
            _ee_prev_signals = stock.get("early_signals", "")
            _early_sigs = []
            if _ee_prev_signals and _ee_prev_signals not in ("—", ""):
                _early_sigs += [s.strip() for s in str(_ee_prev_signals).split("|") if s.strip()]
            _spike_trigs = stock.get("spike_triggers", "")
            if _spike_trigs and _spike_trigs != "—":
                for s in str(_spike_trigs).split("|"):
                    s = s.strip()
                    if s and s not in _early_sigs:
                        _early_sigs.append(s)
            # v12.5: prefix-match dedup — pre-fix, the badge ("EARLY MOVER")
            # and the label ("EARLY MOVER — Act before the crowd") were
            # different strings, so both got appended for 8 stocks in the
            # production run. Now we skip the badge if any existing signal
            # already starts with "EARLY MOVER" (and same for the label).
            def _has_prefix(sig_list, prefix):
                return any(s.upper().startswith(prefix.upper()) for s in sig_list)

            _early_badge = stock.get("early_mover_badge", "")
            if _early_badge and not _has_prefix(_early_sigs, "EARLY MOVER"):
                _early_sigs.append(str(_early_badge))
            _early_label = stock.get("early_label", "")
            if (_early_label and _early_label not in ("EMERGING", "—", "")
                    and not _has_prefix(_early_sigs, "EARLY MOVER")):
                _early_sigs.append(str(_early_label))
            stock["early_signals"] = " | ".join(_early_sigs) if _early_sigs else "—"

            # intel_queries: ensure string not list
            iq = stock.get("intel_queries", "")
            if isinstance(iq, list):
                stock["intel_queries"] = " | ".join(iq)

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 7 & 8: AI INVESTOR CARDS
        # ─────────────────────────────────────────────────────────────────────
        _held_cards_pending = {}   # v17.11.1: always bound
        # v17.14: AI cards are generated LATER — after the Gold picks are logged
        # and the tracker has run — so card scope comes from the SAME Gold result
        # the tracker records (see "SECTION 7/8 (deferred)" before the Excel build).
        final_cards_for_display = []

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 9 & 10: REPORTING & DELIVERY
        # ─────────────────────────────────────────────────────────────────────
        print("📝 [Section 9/10] Constructing Final Deliverables...")
        from reporting.excel_generator import ExcelGeneratorV6
        from reporting.daily_report_generator import DailyReportGenerator

        # v15.8: Prune ETF-filtered stocks before Excel render. These were
        # detected during enrichment (post-symbol_master company_name lookup)
        # but never removed from final_100_list to avoid restructuring the
        # earlier enrichment loop. Here at the Excel hand-off, we drop them
        # so they don't appear in the Full Dashboard / Gold sheets.
        # v17.15: take held-monitor rows out before anything that renders or
        # saves the top-100 view; keep them (fully enriched) for the AI cards.
        _held_monitor_map = {str(s.get("symbol", "")).strip(): s
                             for s in final_100_list if s.get("_held_monitor")}
        final_100_list = [s for s in final_100_list if not s.get("_held_monitor")]
        _pre_prune = len(final_100_list)
        _etf_pruned = [s.get("symbol","?") for s in final_100_list
                        if s.get("_v158_etf_filtered")]
        final_100_list = [s for s in final_100_list
                          if not s.get("_v158_etf_filtered")]
        if _etf_pruned:
            print(f"   🧹 v15.8: pruned {len(_etf_pruned)} ETF/MF leakers post-enrichment: "
                  f"{', '.join(_etf_pruned[:8])}"
                  f"{' (+' + str(len(_etf_pruned)-8) + ' more)' if len(_etf_pruned) > 8 else ''}")

        date_str = target_date.strftime("%Y%m%d")

        market_stats = {
            # v12.7 (#8 FIX): nifty_close now reads the most recent NIFTY 50
            # close, not the 52-week high. Pre-fix both fields mapped to
            # get_nifty_52w_high_from_db() — daily_report_generator mood
            # logic ("BULLISH" if nifty > sma200) was therefore always
            # wrong. NIFTY 50 isn't ingested into daily_prices today, so
            # both fields legitimately return 0.0 — daily_report_generator
            # is patched alongside this to render "—" when both are 0
            # (instead of misleading "BEARISH").
            # v13.x: vix changed 12.0 → 0 here so the daily report renders
            # "—" (matching the same honesty principle as the mood line).
            # The storm score path at master_funnel.py:2648 uses its OWN
            # hardcoded `market_vix=12.0` constant directly — it does NOT
            # read from market_stats — so this change does NOT affect
            # storm score computation. Verified: search the codebase for
            # `market_stats["vix"]` / `mkt.get("vix"` — only consumer is
            # daily_report_generator.
            "nifty_close":   get_nifty_close_from_db(),
            "sensex_close":  0,
            "nifty_52w_high": get_nifty_52w_high_from_db(),
            "fii_net":       get_latest_fii_net_cash(),
            "nifty_200d":    get_nifty_200_sma(),
            "vix":           0,    # v13.x: was 12.0 placeholder; now honest "—" in report
        }
        # v17.11.1: attach the held-position cards computed in Section 7/8.
        market_stats["held_cards"] = _held_cards_pending
        market_stats["nse_snapshot"] = _nse_snap_meta   # v17.13.6 provenance
        # v17.0: market-regime gate — Nifty50 vs 20-day SMA
        # Falls through to BULLISH when Nifty data is unavailable (returns 0.0)
        # so new installations without Nifty price history are not silently broken.
        _nifty_close, _nifty_20d_sma = get_nifty_20d_sma(target_date.strftime("%Y-%m-%d"))
        market_stats["nifty_close"]   = _nifty_close or market_stats.get("nifty_close", 0)
        market_stats["nifty_20d_sma"] = _nifty_20d_sma
        # ── v17.5.1: TOLERANCE-BAND regime gate ──────────────────────────────
        # The original gate was a hard knife-edge: BEARISH whenever close was
        # even a hair below the 20-day SMA. A 20-day SMA is a SLOW signal, so
        # during the first days of a recovery — when spot is rising but the
        # average is still dragged up by the prior selloff — the gate flagged
        # BEARISH and suppressed Gold on days the market actually closed UP.
        # (Observed 29-Jul-2026: Nifty +1.10%, 4th straight gain, close ABOVE
        # its EMAs, yet Gold was suppressed.)
        #
        # The fix: only suppress when spot is MEANINGFULLY below trend, i.e.
        # more than _REGIME_TOLERANCE_PCT under the SMA. Within that band the
        # market is treated as NEUTRAL (Gold allowed) rather than bearish, so a
        # recovering or sideways tape no longer starves the pipeline. A genuine
        # downtrend — spot well under a falling average — still suppresses.
        #
        # SMA<=0 still means "data unavailable" → BULLISH (safe pass), so a bad
        # yfinance fetch degrades to "allow", never to a silent blanket block.
        if _nifty_20d_sma <= 0:
            _market_regime = "BULLISH"          # data missing → do not suppress
        else:
            _gap_pct = (_nifty_close - _nifty_20d_sma) / _nifty_20d_sma * 100.0
            _market_regime = "BEARISH" if _gap_pct < -_REGIME_TOLERANCE_PCT else "BULLISH"
            market_stats["nifty_gap_pct"] = round(_gap_pct, 2)
        market_stats["market_regime"] = _market_regime
        print(f"   📊 Market regime: {_market_regime} "
              f"(Nifty {_nifty_close:.0f} vs 20d-SMA {_nifty_20d_sma:.0f}, "
              f"gap {market_stats.get('nifty_gap_pct', 0):+.2f}%, "
              f"tolerance -{_REGIME_TOLERANCE_PCT:.1f}%)")

        # ── v17.5: BEARISH-REGIME RESILIENCE WATCHLIST refresh ───────────────
        # Reference log ONLY. On a bearish day, record stocks whose trailing
        # 3-day return BEAT the Nifty's (rel strength > 0) — they are bucking
        # a falling market. Nothing here is ever logged as a Gold pick; a
        # listed stock enters Gold only by independently passing all 15 gates
        # on a future run. Writes to gold_resilience_watch only. Wrapped so a
        # failure here can never abort the pipeline.
        try:
            _rw_iso = target_date.strftime("%Y-%m-%d")
            _refresh_resilience_watch(final_100_list, _market_regime, _rw_iso)
        except Exception as _rwe:
            print(f"   ⚠️  Resilience watchlist refresh failed (non-fatal): {_rwe}")

        # Section 10: Excel Dashboard
        if not final_100_list:
            print("❌ CRITICAL: final_100_list is empty — cannot generate Excel.")
            raise ValueError("final_100_list empty at Excel generation — check Stage 2/3 logs.")
        # Fallback: stocks still missing company_name or sector (not in EQUITY_L /
        # NSE index CSVs, e.g. BSE-only, ETFs) get the symbol as display name and
        # "General" as sector so they are never silently dropped from the Excel.
        # Real names will populate on the next full backfill run.
        _fallback_count = 0
        for _s in final_100_list:
            _cn  = str(_s.get("company_name","") or "").strip()
            _sec = str(_s.get("sector","")       or "").strip()
            if _cn  in ("","—","None","0"):
                _s["company_name"] = _s.get("symbol","Unknown")
                _fallback_count += 1
            if _sec in ("","—","None","0"):
                _s["sector"] = "General"
        if _fallback_count:
            print(f"   ℹ️  {_fallback_count} stocks used symbol as fallback name "
                  f"(not in EQUITY_L/NSE CSVs — will resolve after backfill)")

        print(f"   📊 Generating Excel for {len(final_100_list)} stocks...")
        import pytz as _ptz
        _ist = _ptz.timezone("Asia/Kolkata")
        _run_time_ist = datetime.datetime.now(_ist).strftime("%H:%M IST")

        # ── Step A: Load PREVIOUS run scores FIRST (before any write) ────────────
        # This reads yesterday's scores from latest_analysis_results so the
        # Alert Log can show a real delta vs today's scores.
        # If the table is empty (first-ever run) prev_scores = {} → shows '—'.
        # v17.21: first roll every row from an EARLIER date into prev_*, then
        # read prev_* — so a second run on the same trading date (e.g. an AI
        # re-run) still compares against the previous trading date instead of
        # that morning's run (19-Oct-2026 lost BENARAS −15 / KINGFA −5).
        try:
            from database.data_bridge import (roll_previous_day_state as _roll_prev,
                                              load_previous_day_scores as _load_prev_day,
                                              load_previous_score_dates as _load_prev_dates)
            _run_iso = target_date.strftime("%Y-%m-%d")
            _roll_prev(_run_iso)
            _prev_scores = _load_prev_day(_run_iso)
            market_stats["prev_dates"] = _load_prev_dates(_run_iso)
        except Exception as _pse:
            print(f"   ⚠️  previous-day scores unavailable: {_pse}")
            _prev_scores = {}

        # ── Step B: Save TODAY's scores (for NEXT run to use as prev_scores) ─────
        # Must run AFTER loading prev_scores — otherwise we'd compare today
        # against today and Score Δ would always be 0.
        #
        # v11.0.2: BEFORE we overwrite the table with today's verdicts, compute
        # verdict-streak counters (chronic-AVOID for feature B, recovery for
        # feature C). update_verdict_streaks() reads PREVIOUS values via
        # get_prior_analysis_map() (which still reflects yesterday's data
        # because we haven't INSERTed yet), then writes the new streaks via
        # UPDATE. It also stamps `consecutive_avoid_quarters`,
        # `consecutive_recovery_quarters`, and `turnaround_candidate` onto each
        # stock dict so the Excel/report layers can read them in-process.
        try:
            from database.data_bridge import update_verdict_streaks as _upd_streaks
            _streak_summary = _upd_streaks(final_100_list,
                                           run_date=target_date.strftime("%Y-%m-%d"))
            _n_avoid_chronic    = sum(1 for v in _streak_summary.values() if v.get("avoid", 0) >= 2)
            _n_turnaround       = sum(1 for v in _streak_summary.values() if v.get("recovery", 0) >= 2)
            print(f"   🔁 Verdict streaks updated: chronic-AVOID={_n_avoid_chronic}, "
                  f"turnaround candidates={_n_turnaround}")
        except Exception as _str_e:
            print(f"   ⚠️  Streak update skipped: {_str_e}")

        try:
            import sqlite3 as _sq_lar
            _conn_lar = _sq_lar.connect("market_data.db")
            _date_lar = target_date.strftime("%Y-%m-%d")
            for _s_lar in final_100_list:
                # v17.21: UPSERT instead of INSERT OR REPLACE — REPLACE deletes
                # the row first, which would wipe the prev_* columns that
                # roll_previous_day_state() filled (a same-date re-run needs
                # them). Only the columns listed here are updated.
                _conn_lar.execute(
                    """
                    INSERT INTO latest_analysis_results
                        (symbol, date, composite_score, early_score,
                         spike_score, storm_score, cfv, mos_pct, verdict,
                         consecutive_avoid_quarters, consecutive_recovery_quarters)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        date = excluded.date,
                        composite_score = excluded.composite_score,
                        early_score = excluded.early_score,
                        spike_score = excluded.spike_score,
                        storm_score = excluded.storm_score,
                        cfv = excluded.cfv,
                        mos_pct = excluded.mos_pct,
                        verdict = excluded.verdict,
                        consecutive_avoid_quarters = excluded.consecutive_avoid_quarters,
                        consecutive_recovery_quarters = excluded.consecutive_recovery_quarters
                    """,
                    (
                        str(_s_lar.get("symbol", "") or ""),
                        _date_lar,
                        float(_s_lar.get("composite_score", 0) or 0),
                        float(_s_lar.get("early_entry_score", 0) or 0),
                        int(_s_lar.get("spike_count", 0) or 0),
                        float(_s_lar.get("storm_score", 0) or 0),
                        float(_s_lar.get("cfv", 0) or 0),
                        float(_s_lar.get("mos_pct", 0) or 0),
                        str(_s_lar.get("verdict", "") or ""),
                        int(_s_lar.get("consecutive_avoid_quarters", 0) or 0),
                        int(_s_lar.get("consecutive_recovery_quarters", 0) or 0),
                    )
                )
            _conn_lar.commit()
            _conn_lar.close()
            print(f"   💾 Saved {len(final_100_list)} scores → next run will compute Δ")
        except Exception as _lar_e:
            print(f"   ⚠️  Could not save analysis results: {_lar_e}")

        # v17.26: keep today's ratings, and look at what became of earlier ones.
        market_stats["figure_check"] = _fig_result
        try:
            import sqlite3 as _sq_rh
            from analysis import rating_history as _rh
            _run_rh = target_date.strftime("%Y-%m-%d")
            _conn_rh = _sq_rh.connect("market_data.db")
            try:
                _seeded = _rh.seed(_conn_rh)
                market_stats["buy_followup"] = _rh.followup(_conn_rh, final_100_list, _run_rh)
                _kept = _rh.record(_conn_rh, final_100_list, _run_rh, GOLD_RULE_VERSION)
            finally:
                _conn_rh.close()
            print(f"   🔍 Rating history: {_kept} ratings stored for {_run_rh}"
                  + (f" · {_seeded} from past dashboards added" if _seeded else "")
                  + f" · {len(market_stats['buy_followup'])} BUY of the day before no longer a BUY")
        except Exception as _rhe:
            print(f"   ⚠️  Rating history skipped: {_rhe}")

        # v11.0.2: Prune any runtime-allowlist entries that haven't been seen
        # in 30+ days (i.e. delisted or symbol-renamed). Quality-independent.
        try:
            from ingestion.allowlist_maintainer import prune_runtime_allowlist
            _pruned = prune_runtime_allowlist(today_iso=target_date.strftime("%Y-%m-%d"))
            if _pruned > 0:
                print(f"   🧹 Allowlist auto-prune: removed {_pruned} stale runtime entries (>30d absent)")
        except Exception as _pe:
            print(f"   ⚠️  Allowlist prune skipped: {_pe}")
        excel_gen = ExcelGeneratorV6(final_100_list, date_str,
                                     run_time=_run_time_ist,
                                     prev_scores=_prev_scores,
                                     gap_days=_missed_trading_days,
                                     market_stats=market_stats)

        # ─────────────────────────────────────────────────────────────────────
        # v14.0/v14.1 — OUTCOME TRACKING: Log Gold-sheet picks BEFORE Excel build
        # ─────────────────────────────────────────────────────────────────────
        # v14.1.2 ORDERING FIX: This hook used to fire AFTER generate_excel_reports().
        # That meant the Performance sheet rendered using only YESTERDAY's data —
        # today's Gold picks weren't logged yet when the sheet was built. User saw
        # today's Gold picks finally appear in the Performance sheet only on Day+1.
        # Off-by-one-day display bug.
        #
        # Fix: log first, render Performance sheet second. Now today's sheet shows
        # today's stocks correctly. Functional behaviour of _get_gold() is unchanged
        # — it filters self.df by the 11 Gold criteria and depends only on the
        # constructor having run, not on generate_excel_reports() having executed.
        #
        # Capture every stock that made it into the Gold sheet (clears all 11
        # strict gates) into the gold_recommendations table for forward outcome
        # tracking. First-appearance rule: skip symbols that already have an
        # OPEN recommendation (still being tracked from a prior day). Once that
        # recommendation closes (T1/SL/expired), the symbol becomes eligible
        # to be re-recommended.
        #
        # All numeric/string conversions defensive — DB writes wrap each
        # symbol in its own try so a single bad row can't abort the loop.
        try:
            from database.data_bridge import (
                has_open_recommendation, insert_gold_recommendation,
                increment_reappearance, horizon_to_expiry_days
            )
            from datetime import datetime as _dt_v14, timedelta as _td_v14
            _gold_df = excel_gen._get_gold()
            # v17.24: stocks that passed every gate except "not plain DEEP VALUE"
            # are logged after the Gold picks as a comparison group. They are not
            # recommended, sized or carded; the tracker only measures them.
            _ctrl_df = excel_gen._gold_control()
            _ctrl_logged = 0
            _today_iso = target_date.strftime("%Y-%m-%d")
            _logged = 0
            _skipped_open = 0
            _skipped_err = 0
            _reappeared = 0   # v14.1: count of skipped re-appearances tracked
            for _group, _grow in ([("GOLD", _r) for _, _r in _gold_df.iterrows()]
                                  + [("CONTROL", _r) for _, _r in _ctrl_df.iterrows()]):
                _sym_g = str(_grow.get("symbol", "") or "").strip()
                if not _sym_g:
                    _skipped_err += 1
                    continue
                # First-appearance only: skip if already being tracked.
                # v14.1: when skipping, also increment the reappearance
                # counter on the original row for diagnostic visibility.
                if _group == "CONTROL":
                    if has_open_recommendation(_sym_g):
                        continue          # already measured as a Gold position
                    if has_open_recommendation(_sym_g, "CONTROL"):
                        increment_reappearance(_sym_g, _today_iso, "CONTROL")
                        continue
                elif has_open_recommendation(_sym_g):
                    _skipped_open += 1
                    if increment_reappearance(_sym_g, _today_iso):
                        _reappeared += 1
                    continue
                # Parse entry_range string (format like "95.5–101.2") to lo/hi floats
                _entry_lo_v, _entry_hi_v = 0.0, 0.0
                _er_raw = str(_grow.get("entry_range", "") or "")
                # entry_range uses U+2013 (en-dash) as separator
                _er_clean = _er_raw.replace("₹", "").replace(",", "").strip()
                # split on either en-dash or hyphen
                _er_parts = _er_clean.replace("–", "|").replace("-", "|").split("|")
                if len(_er_parts) == 2:
                    try:
                        _entry_lo_v = float(_er_parts[0].strip())
                        _entry_hi_v = float(_er_parts[1].strip())
                    except (ValueError, TypeError):
                        pass
                # Defensive numeric coercion for SL / T1 / T2 / T3
                def _num(_v):
                    try:
                        return float(str(_v).replace("₹", "").replace(",", "").strip())
                    except (ValueError, TypeError):
                        return 0.0
                _cmp_v = _num(_grow.get("close", 0))
                _sl_v  = _num(_grow.get("stop_loss", 0))
                _t1_v  = _num(_grow.get("t1", 0))
                _t2_v  = _num(_grow.get("t2", 0))
                _t3_v  = _num(_grow.get("t3", 0))
                # Compute predicted_rr (T1-based, matches the Excel column)
                _entry_mid_v = (_entry_lo_v + _entry_hi_v) / 2 if (_entry_lo_v > 0 and _entry_hi_v > 0) else _cmp_v
                _pred_rr = 0.0
                if _entry_mid_v > _sl_v > 0 and _t1_v > _entry_mid_v:
                    _pred_rr = round((_t1_v - _entry_mid_v) / (_entry_mid_v - _sl_v), 2)
                # v14.1: read time horizon (the dict key is "horizon", not
                # "time_horizon" — v14.0 had this wrong, leaving the column
                # empty for all production rows). Map to expiry days and
                # pre-compute expiry_date.
                _horizon_v = str(_grow.get("horizon", "") or "")
                _expiry_days_v = horizon_to_expiry_days(_horizon_v)
                try:
                    _rec_dt = _dt_v14.strptime(_today_iso, "%Y-%m-%d").date()
                    _expiry_date_v = (_rec_dt + _td_v14(days=_expiry_days_v)).strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    _expiry_date_v = ""
                # v17.21: size at LOG time against the positions open NOW
                # (today's earlier picks are already inserted), and show the
                # same number on every sheet.
                _alloc_v = _num(_grow.get("suggested_alloc_pct", 0))
                _why_v = str(_grow.get("alloc_rationale", "") or "")
                try:
                    _a_new, _w_new = (_alloc_for_log(dict(_grow)) if _group == "GOLD"
                                      else (None, None))
                    if _a_new is not None:
                        _alloc_v, _why_v = float(_a_new), str(_w_new)
                        for _ix in excel_gen.df.index[excel_gen.df["symbol"] == _sym_g]:
                            excel_gen.df.at[_ix, "suggested_alloc_pct"] = _alloc_v
                            excel_gen.df.at[_ix, "alloc_rationale"] = _why_v
                        for _st in final_100_list:
                            if str(_st.get("symbol", "")).strip() == _sym_g:
                                _st["suggested_alloc_pct"] = _alloc_v
                                _st["alloc_rationale"] = _why_v
                except Exception as _rze:
                    print(f"   ⚠️  v17.21 log-time sizing kept Section-6 value for {_sym_g}: {_rze}")
                # Insert
                _rec = {
                    "recommendation_date":   _today_iso,
                    "symbol":                _sym_g,
                    "company_name":          str(_grow.get("company_name", "") or ""),
                    "sector":                str(_grow.get("sector", "") or ""),
                    "cap_category":          str(_grow.get("cap_category", _grow.get("cap_badge", "")) or ""),
                    "cmp_at_recommendation": _cmp_v,
                    "entry_low":             _entry_lo_v,
                    "entry_high":            _entry_hi_v,
                    "stop_loss":             _sl_v,
                    "t1":                    _t1_v,
                    "t2":                    _t2_v,
                    "t3":                    _t3_v,
                    "cfv":                   _num(_grow.get("cfv", 0)),
                    "mos_pct":               _num(_grow.get("mos_pct", 0)),
                    "composite_score":       _num(_grow.get("composite_score", 0)),
                    "early_entry_score":     _num(_grow.get("early_entry_score", 0)),
                    "quick_pick_label":      str(_grow.get("label", "") or ""),
                    "verdict":               str(_grow.get("verdict", "") or ""),
                    "time_horizon":          _horizon_v,    # v14.1: now reads the right key
                    "predicted_rr":          _pred_rr,
                    "expiry_days":           _expiry_days_v,
                    "expiry_date":           _expiry_date_v,
                    # v15.0: audit trail of multi-factor context at log time
                    # so post-hoc analysis can answer "did high-regime picks
                    # do worse than low-regime?" etc. original_stop_loss is
                    # frozen at log time; stop_loss may be updated by trailing
                    # later, but original_stop_loss preserves the entry contract.
                    "original_stop_loss":    _sl_v,  # = stop_loss at log time
                    "atr_at_rec":            _num(_grow.get("atr_at_rec", 0)),
                    "regime_at_rec":         str(_grow.get("regime_at_rec", "neutral") or "neutral"),
                    "next_earnings_date":    str(_grow.get("next_earnings_date", "") or ""),
                    # v15.7: risk-parity sizing frozen at log time. v15.5
                    # already populated these on the stock dict during the
                    # SL/T computation block. Freezing them at INSERT time
                    # means the Performance sheet can render them later
                    # without re-querying or re-computing.
                    "suggested_alloc_pct":   _alloc_v,   # v17.21: log-time sizing
                    "alloc_rationale":       _why_v,
                    "rule_version":          GOLD_RULE_VERSION,   # v17.21
                    "track_group":           _group,               # v17.24
                }
                if insert_gold_recommendation(_rec):
                    if _group == "CONTROL":
                        _ctrl_logged += 1
                    else:
                        _logged += 1
                else:
                    _skipped_err += 1
            # v14.1: enriched console output — adds reappearance count
            _msg = (f"   📈 v14.1 outcome tracking: logged {_logged} Gold pick(s) "
                    f"(skipped {_skipped_open} already-open")
            if _reappeared > 0:
                _msg += f", {_reappeared} reappearance(s) counted"
            if _skipped_err > 0:
                _msg += f", {_skipped_err} error"
            _msg += ")"
            print(_msg)
            if len(_gold_df):       # v17.27: what the longer list adds
                _from = [bool(_x) for _x in _gold_df.get("in_core", [])]
                print(f"   🥇 Gold today: {len(_gold_df)} of {len(final_100_list)} stocks — {sum(_from)} from the first "
                      f"{sum(bool(_s.get('in_core')) for _s in final_100_list)}, {len(_gold_df) - sum(_from)} from the others: "
                      + ", ".join(str(x) for x in _gold_df["symbol"]))
            if len(_ctrl_df):
                print(f"   🧪 Left out only by the DEEP VALUE label or the {GOLD_MOS_MAX}% fair-value limit: "
                      f"{len(_ctrl_df)} stock(s) — not Gold picks, tracked as the comparison group "
                      f"({_ctrl_logged} new): "
                      + ", ".join(str(x) for x in _ctrl_df["symbol"].tolist()[:12]))
        except Exception as _v14e:
            print(f"   ⚠️  v14.0 Gold logging skipped: {_v14e}")
        # ── v17.22.4: positions open BEFORE the tracker ─────────────────────
        # Kept so that, after the tracker, a position it closed in this run can
        # be recognised (see the held-levels block after the tracker).
        try:
            from database.data_bridge import get_open_recommendation_levels
            _open_before_tracker = {_rec_key(r) for r in get_open_recommendation_levels()}
        except Exception as _obe:
            _open_before_tracker = set()
            print(f"   ⚠️  v17.22.4 open-position snapshot skipped (non-fatal): {_obe}")
        # ── v17.20: say WHY the Gold sheet is empty ─────────────────────────
        # Prints nothing when Gold has stocks. When it is empty: on a BEARISH
        # day, the regime gate (and how many stocks it held back); on any other
        # day, the gate-by-gate funnel, the gate that emptied it and the stocks
        # that were one gate short, with the failing value. Uses the same gate
        # masks as _get_gold() (excel_gen._gold_gates), so the explanation can
        # never disagree with the sheet. Diagnostic only — never blocks the run.
        try:
            for _gl in excel_gen.gold_funnel_log_lines():
                print(_gl)
        except Exception as _gfe:
            print(f"   ⚠️  Gold-empty reason not logged (non-fatal): {type(_gfe).__name__}: {_gfe}")
        # ─────────────────────────────────────────────────────────────────────
        # v14.1.3 — RUN OUTCOME TRACKER before Excel build
        # ─────────────────────────────────────────────────────────────────────
        # Walks every OPEN recommendation forward through the daily_prices we
        # just ingested. Refreshes current_price, current_pnl_pct, max_runup_pct,
        # max_drawdown_pct on still-OPEN rows; closes any row whose price hit
        # SL/T1/T2/T3 today; expires rows past their horizon window.
        #
        # Pre-v14.1.3, the tracker was a separate script (`python track_outcomes.py`)
        # that the user had to remember to run separately. In production it never
        # ran, so OPEN-row prices were frozen at insertion-time CMP forever.
        # User saw current_price == cmp_at_recommendation, P&L=0, max_runup=0
        # for every position regardless of how the stock had moved.
        #
        # Fix: invoke from inside the pipeline so it runs automatically. This MUST
        # come AFTER the v14 hook (which logs today's new picks) and BEFORE the
        # Excel build (so the Performance sheet sees fresh tracker output).
        # Idempotent — safe to re-run; closed rows are skipped via WHERE
        # outcome_type='OPEN' filter inside get_open_recommendations().
        try:
            from track_outcomes import main as _tracker_main
            _tracker_main()
        except Exception as _tex:
            print(f"   ⚠️  v14.1.3 tracker run skipped: {_tex}")
        # ── v17.21: stocks already held show the levels being tracked ───────
        # Entry / SL / Target / horizon / allocation of every OPEN position
        # logged before today replace the values re-computed from today's
        # price, on all sheets and in the AI-card inputs (levels are frozen at
        # log time — rule 19). Gold gates do not read these fields.
        # v17.22.4: applied AFTER the tracker, so a position it closed in this
        # run is no longer shown as held; such a stock keeps today's levels and
        # its Sizing Rationale says the previous pick closed (_note_closed_this_run).
        try:
            from database.data_bridge import (get_open_recommendation_levels,
                                              get_closed_recommendations)
            _open_after_tracker = get_open_recommendation_levels()
            _held_stocks = list(final_100_list) + list(_held_monitor_map.values())
            _n_held = _apply_tracked_levels(excel_gen.df, _held_stocks,
                                            _open_after_tracker,
                                            target_date.strftime("%Y-%m-%d"))
            if _n_held:
                print(f"   📌 v17.21: {_n_held} held stock(s) shown with their tracked "
                      f"entry / SL / Target / allocation")
            _closed_now = _open_before_tracker - {_rec_key(r) for r in _open_after_tracker}
            if _closed_now:
                _closed_rows = [r for r in get_closed_recommendations(_CLOSED_OUTCOMES)
                                if _rec_key(r) in _closed_now]
                _n_closed = _note_closed_this_run(excel_gen.df, _held_stocks, _closed_rows)
                if _n_closed:
                    print(f"   📌 v17.22.4: {_n_closed} stock(s) whose position closed in this "
                          f"run shown with today's levels (not held any more): "
                          + ", ".join(sorted({_rec_key(r)[0] for r in _closed_rows})))
        except Exception as _tle:
            print(f"   ⚠️  v17.21 tracked-levels display skipped (non-fatal): {_tle}")
        # ─────────────────────────────────────────────────────────────────────
        # NOW build the Excel — Performance sheet will see today's freshly-logged
        # Gold picks AND refreshed price/P&L data from the tracker.
        # ─────────────────────────────────────────────────────────────────────
        print("🤖 [Section 7/8 — deferred, v17.14] Generating AI Cards for Gold + open positions...")

        # v10.13 FIX #1 — Skip AI calls for AVOID-verdict stocks.
        # Saved LLM calls (observed ~8-10% waste on stocks the scoring
        # engine already flagged below the 38 AVOID floor). Since v17.10 the
        # card scope is Gold picks + open positions, so this rarely fires. The skipped stocks
        # receive a fixed placeholder message for Block H instead of a blank.
        # v12.6 (#14): standardised placeholder format. All three "no
        # analysis" cases (default-pending / AVOID-skip / quota-skip) now
        # start with "[AI " and bracket the reason — easier to grep and
        # filter, easier for users to interpret at a glance.
        _AVOID_PLACEHOLDER = (
            "[AI skipped — verdict AVOID, score below 38 floor. "
            "No research value in generating a Block H narrative for a stock "
            "that failed the universal quality bar — see Verdict, Score, and "
            "forensic columns for the drop reasons.]"
        )
        # ── v17.10: SCOPE investor cards to Gold picks + currently-held ────
        # Previously every non-AVOID stock (~97) got a narrative card. Nobody
        # reads 97 paragraphs daily, and it cost ~$1/day. Cards now go ONLY to:
        #   (a) stocks that will qualify for the Gold sheet today, and
        #   (b) positions currently OPEN in the performance tracker.
        # Everyone else gets a clear placeholder. Gold membership is decided by
        # the SAME _get_gold() the Excel sheet uses (no duplicated gate logic),
        # so the cards target exactly the stocks that appear on the Gold sheet.
        # Fully fail-safe: any error here falls back to "cards for none" with
        # placeholders, never a crash.
        _card_syms = set()
        try:
            # v17.14: use the SAME generator (and therefore the same regime and
            # data) that renders the Gold sheet and logged today's picks. The
            # previous separate pre-check at Section 7/8 disagreed with the real
            # Gold sheet (23-Sep: SUNTV/NATIONALUM were Gold but got no card) and
            # _get_gold() swallows errors, so the mismatch was silent.
            _gold_df = excel_gen._get_gold()
            if _gold_df is not None and not _gold_df.empty and "symbol" in _gold_df.columns:
                _card_syms.update(str(x).strip() for x in _gold_df["symbol"].tolist())
        except Exception as _gse:
            print(f"   ⚠️  Card scope: Gold pre-check failed (non-fatal): {_gse}")
        _held_recs = {}   # symbol -> tracker row (for held stocks NOT in top-100)
        try:
            from database.data_bridge import get_open_recommendations
            from analysis.performance_window import in_window as _in_window
            for _orec in (get_open_recommendations(gold_only=True) or []):
                if not _in_window(_orec.get("recommendation_date")):
                    continue            # v17.25: not on the Performance sheet
                _hs = str(_orec.get("symbol", "")).strip()
                if _hs:
                    _card_syms.add(_hs)
                    _held_recs[_hs] = _orec
        except Exception as _hse:
            print(f"   ⚠️  Card scope: held-positions lookup failed (non-fatal): {_hse}")
        _card_syms.discard("")

        _NOT_IN_SCOPE_PLACEHOLDER = (
            "[AI skipped — narrative cards are generated only for Gold picks and "
            "currently-held positions (v17.10). See Verdict, Score and forensic "
            "columns for this stock's full quantitative picture.]"
        )
        _ai_input_stocks = []     # stocks that will be sent to the LLM
        _avoid_indices   = set()  # AVOID verdict → AVOID placeholder
        _scope_indices   = set()  # not Gold / not held → scope placeholder
        for _idx, _stock in enumerate(final_100_list):
            _v = str(_stock.get("verdict", "") or "").upper()
            _sy = str(_stock.get("symbol", "") or "").strip()
            if _v.startswith("AVOID"):
                _avoid_indices.add(_idx)
            elif _sy not in _card_syms:
                _scope_indices.add(_idx)
            else:
                _ai_input_stocks.append(_stock)

        # v17.10.1 FIX: held positions are usually NOT in today's top-100 (they
        # were picked days ago and have since rotated out). The loop above only
        # sees final_100_list, so those positions silently got no card. Build a
        # card input for each held stock absent from the dashboard, using its
        # tracker row (entry, SL, target, P&L, days held) — the most relevant
        # context for a stock you actually hold. Their cards are stored in
        # _held_cards and surfaced on the Performance sheet (they have no
        # dashboard row to write into).
        _top100_syms = {str(_st.get("symbol", "") or "").strip() for _st in final_100_list}
        _held_extra = []
        for _hs, _hrec in _held_recs.items():
            if _hs in _top100_syms:
                continue          # already handled by the loop above
            try:
                _cmp = float(_hrec.get("cmp_at_recommendation", 0) or 0)
                _sl  = float(_hrec.get("stop_loss", 0) or 0)
                _t1  = float(_hrec.get("t1", 0) or 0)
                _ctx = (f"CURRENTLY HELD since {_hrec.get('recommendation_date','')}. "
                        f"Entry {_cmp:.2f}, SL {_sl:.2f}, Target {_t1:.2f}. "
                        f"Max runup {float(_hrec.get('max_runup_pct',0) or 0):+.1f}%, "
                        f"max drawdown {float(_hrec.get('max_drawdown_pct',0) or 0):+.1f}%. "
                        f"Focus the card on: hold / trim / exit guidance vs SL and Target.")
                # v17.15: use the FULLY ENRICHED row for this held stock (built by
                # held-position monitoring after Stage 3) so the card sees today's
                # price, fundamentals, technicals, fair value and news. The entry,
                # SL and Target are the FROZEN levels from the tracker, not today's
                # recomputed ones — those are what the position is managed against.
                _enr = _held_monitor_map.get(_hs)
                if _enr:
                    _d = dict(_enr)
                    _d.update({"stop_loss": _sl, "t1": _t1,
                               "entry_price": _cmp,
                               "recommendation_date": str(_hrec.get("recommendation_date", "") or ""),
                               "max_runup_pct": float(_hrec.get("max_runup_pct", 0) or 0),
                               "max_drawdown_pct": float(_hrec.get("max_drawdown_pct", 0) or 0),
                               "_held_context": _ctx})
                    _held_extra.append(_d)
                    continue
                # Fallback (stock did not trade today): tracker stub, clearly labelled.
                _held_extra.append({
                    "symbol": _hs,
                    "company_name": _hs,
                    "verdict": "HELD POSITION",
                    "composite_score": float(_hrec.get("composite_score", 0) or 0),
                    "quick_pick_label": str(_hrec.get("quick_pick_label", "") or ""),
                    "time_horizon": str(_hrec.get("time_horizon", "") or ""),
                    "close": _cmp,          # entry — no price for this stock today
                    "entry_price": _cmp,
                    "stop_loss": _sl, "t1": _t1,
                    "recommendation_date": str(_hrec.get("recommendation_date", "") or ""),
                    "max_runup_pct": float(_hrec.get("max_runup_pct", 0) or 0),
                    "max_drawdown_pct": float(_hrec.get("max_drawdown_pct", 0) or 0),
                    "_held_context": _ctx + " NOTE: this stock has no market data for "
                                     "today, so only the position levels are available.",
                })
            except Exception as _hxe:
                print(f"   ⚠️  Card scope: could not build held input for {_hs}: {_hxe}")
        _ai_input_stocks.extend(_held_extra)

        print(f"   🎯 Card scope: {len(_ai_input_stocks)} stock(s) "
              f"(Gold + held; {len(_held_extra)} held not among today's stocks) · "
              f"{len(_scope_indices)} out of scope · {len(_avoid_indices)} AVOID")

        if _ai_input_stocks:
            # v17.22.3: cards are cached per stock for the TRADING date this run
            # processes, so a re-run (or "Re-run jobs") pays only for stocks
            # that have no card yet — not for the whole set again.
            investor_cards_text = get_ai_analysis(pd.DataFrame(_ai_input_stocks),
                                                  trade_date=target_date)
        else:
            investor_cards_text = ""

        # Map AI analysis back — skipped stocks keep placeholder, rest read
        # positionally from the LLM output (same behavior as pre-v10.13
        # for non-AVOID stocks, so no regression in mapping quality).
        # v17.14: map cards BY SYMBOL, not by position. The old code split the
        # whole LLM output on blank lines and handed the n-th paragraph to the
        # n-th stock — but one card has several paragraphs, so text drifted onto
        # the wrong stocks, and a single failure placeholder for a batch landed on
        # the first stock only (the rest showed "Analysis pending"). The prompt
        # now requires "=== CARD: <SYMBOL> ===" before each card, and failure
        # placeholders carry the same marker per stock (ai_analyst._mark_batch).
        import re as _re_cards
        _card_by_sym = {}
        _txt = investor_cards_text or ""
        _parts = _re_cards.split(r"^\s*=== CARD:\s*([^=\n]+?)\s*===\s*$", _txt, flags=_re_cards.M)
        # _parts = [preamble, sym1, body1, sym2, body2, ...]
        for _k in range(1, len(_parts) - 1, 2):
            _sym_k = _parts[_k].strip().upper()
            _body = _parts[_k + 1].strip()
            if _sym_k and _body and _sym_k not in _card_by_sym:
                _card_by_sym[_sym_k] = _body
        _in_scope_n = len(_ai_input_stocks)
        if not _card_by_sym and _txt.strip():
            # No markers at all (cached pre-v17.14 text or a single whole-run
            # placeholder): a lone in-scope stock can take it verbatim; otherwise
            # apply it only if it is a placeholder, never guess an attribution.
            if _in_scope_n == 1:
                _card_by_sym[str(_ai_input_stocks[0].get("symbol", "")).strip().upper()] = _txt.strip()
            elif _txt.strip().startswith("[AI"):
                for _st in _ai_input_stocks:
                    _card_by_sym[str(_st.get("symbol", "")).strip().upper()] = _txt.strip()
        _mapped_n = 0
        _MISSING = "[AI card not returned for this stock — see run log for the batch result]"
        for i, stock in enumerate(final_100_list):
            if i in _avoid_indices:
                stock["Analysis_Summary_Block_H"] = _AVOID_PLACEHOLDER
                continue
            if i in _scope_indices:   # v17.10
                stock["Analysis_Summary_Block_H"] = _NOT_IN_SCOPE_PLACEHOLDER
                continue
            _c = _card_by_sym.get(str(stock.get("symbol", "")).strip().upper())
            stock["Analysis_Summary_Block_H"] = _c if _c else _MISSING
            _mapped_n += 1 if _c else 0
        _held_cards = {}
        for _hx in _held_extra:
            _c = _card_by_sym.get(str(_hx.get("symbol", "")).strip().upper())
            _held_cards[_hx["symbol"]] = _c if _c else _MISSING
            _mapped_n += 1 if _c else 0
        print(f"   🗂  AI cards mapped by symbol: {_mapped_n}/{_in_scope_n}")
        # v17.11.1 FIX: market_stats is not created until Section 9/10 (below).
        # Writing to it here raised UnboundLocalError and crashed the run.
        # Park the cards in a plain local; merged into market_stats once it exists.
        # v17.14: key held_cards for EVERY carded symbol, not only held stocks
        # outside the top 100 — a held stock that is also in today's top 100
        # (e.g. a pick logged today) otherwise showed "—" on the Performance sheet.
        for _st in final_100_list:
            _sy = str(_st.get("symbol", "") or "").strip()
            if _sy in _card_syms and _sy not in _held_cards:
                _held_cards[_sy] = _st.get("Analysis_Summary_Block_H", "") or ""
        _held_cards_pending = _held_cards
        market_stats["held_cards"] = _held_cards_pending
        # v17.24.1: say on the dashboard and in the e-mail when the LLM part failed.
        from ai.llm_errors import missing_ai_note
        market_stats["ai_note"] = missing_ai_note(final_100_list, _held_cards_pending)
        if market_stats["ai_note"]:
            print(f"   ⚠️  {market_stats['ai_note']}")
        market_stats["gold_symbols"] = [str(s) for s in excel_gen._get_gold().get("symbol", [])]     # text report
        # v17.25: Nifty 50 daily changes for "Better Than Nifty" (None = shown as —).
        from analysis.market_beta import nifty_returns
        market_stats["nifty_returns"] = nifty_returns()
        try:                                                    # v17.26
            _conn_rh = _sq_rh.connect("market_data.db")
            try:
                market_stats["rating_check"] = _rh.results(_conn_rh, market_stats["nifty_returns"])
            finally:
                _conn_rh.close()
        except Exception as _rhe:
            print(f"   ⚠️  Rating Check skipped: {_rhe}")
        # The generator built its DataFrame before cards existed; copy the card
        # text in by symbol so the Full Dashboard / Gold sheet show it.
        try:
            _cmap = {str(_st.get("symbol", "") or "").strip():
                     _st.get("Analysis_Summary_Block_H", "") for _st in final_100_list}
            if "symbol" in excel_gen.df.columns:
                _mapped = excel_gen.df["symbol"].astype(str).str.strip().map(_cmap)
                if "Analysis_Summary_Block_H" in excel_gen.df.columns:
                    _mapped = _mapped.fillna(excel_gen.df["Analysis_Summary_Block_H"])
                excel_gen.df["Analysis_Summary_Block_H"] = _mapped.fillna("—")
        except Exception as _syncx:
            print(f"   ⚠️  card sync into Excel frame failed (non-fatal): {_syncx}")

        # Format investor cards for text report
        final_cards_for_display = []
        for stock in final_100_list:
            try:
                card = formatter.format_investor_card(stock)
                final_cards_for_display.append(card)
            except Exception as e:
                final_cards_for_display.append(
                    f"{stock.get('symbol', '?')} — card formatting error: {e}"
                )
        master_file, gold_file = excel_gen.generate_excel_reports()
        print(f"   ✅ Excel saved: {master_file}")

        # Section 9: Daily Research Report (text)
        report_txt = DailyReportGenerator(
            final_100_list, market_stats
        ).generate_research_report()

        report_filename = f"Daily_Analysis_Report_{date_str}.txt"
        with open(report_filename, "w", encoding="utf-8") as f:
            f.write(report_txt)
            f.write("\n\n" + "=" * 60 + "\n\n")
            f.write("--- QUICK INVESTOR CARDS (SECTION 8) ---\n")
            f.write("\n\n".join(final_cards_for_display))

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 12: EMAIL DELIVERY
        # ─────────────────────────────────────────────────────────────────────
        from reporting.email_service import send_analysis_email
        attachments = [master_file, gold_file, report_filename]
        attachments = [a for a in attachments if a and os.path.exists(a)]
        _mailed = send_analysis_email(attachments=attachments, note=market_stats.get("ai_note", ""))

        # ─────────────────────────────────────────────────────────────────────
        # SECTION 13: DB MAINTENANCE
        # ─────────────────────────────────────────────────────────────────────
        enforce_circular_queue("market_data.db")



        # Log run stats
        import sqlite3
        conn = sqlite3.connect("market_data.db")
        conn.execute("""
            INSERT OR REPLACE INTO run_stats
            (run_date, total_universe, stage1_passed, stage2_passed,
             stage3_selected, gate_check_result, bse_available)
            VALUES (?, ?, ?, ?, ?, 'RUN_SUCCESS', ?)
        """, (
            target_date.strftime("%Y-%m-%d"),
            len(all_stocks),
            len(stage1_candidates),
            len(stage2_qualified),
            len(final_100_list),
            int(bse_available),
        ))
        conn.commit()
        conn.close()

        print(f"✅ Pipeline Execution Success for {target_date}.")
        _set_run_status("OK" if _mailed else "NOT_MAILED", f"Trading day {target_date}")

    except Exception as e:
        import traceback
        print(f"❌ CRITICAL FAILURE: {e}")
        _set_run_status("ERROR", type(e).__name__)   # public page: no error text
        traceback.print_exc()
        try:
            from reporting.email_service import send_analysis_email
            send_analysis_email(is_error=True, error_msg=str(e))
        except Exception:
            pass

    finally:
        # Always close BSE session and clean up temp files..
        _close_bse_client()


if __name__ == "__main__":
    run_master_pipeline()