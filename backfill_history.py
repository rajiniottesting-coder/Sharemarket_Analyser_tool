"""
backfill_history.py  —  400-day Market Data Backfill
======================================================
Populates ALL tables needed to make the Excel dashboard show real values:

  daily_prices         — OHLCV + delivery + 52w_high/low + day_chg_pct per day
  symbol_master        — company_name, sector, cap_category, isin, bse_code
  technical_indicators — SMA200, RSI14, MACD, ADX, OBV, Supertrend etc.
  weekly_momentum      — 2w/4w/6w/8w change % per symbol per date
  delivery_stats       — daily delivery % per symbol
  fo_participant_data  — FII/DII net flows
  (preserves all existing tables: watchlist, run_stats, v7_intelligence, etc.)

INSTALL (one-time):
    pip install pandas requests pytz bse

BSE: uses `bse` pip package — handles Akamai bot-detection internally.
NSE: uses direct archive URL with session warm-up.

v12.7 (this release) — comprehensive dual-listed integrity pass:
  Twelve bugs found in the v12.6.1 audit, all rooted in the same shape:
  daily_prices stores one row per (symbol, date, exchange), so dual-listed
  symbols have 2× rows on every date. Pre-v12.7 several functions ran
  groupby('symbol') / WHERE symbol=? without an exchange filter, producing
  either silent crashes (#1), half-period rolling windows (#2, #3, #6, #7),
  6-month-stale price series (#5, fixed in master_funnel/data_bridge),
  or marginally wrong CMP lookups (#9). v12.7 patches every per-symbol
  reader to filter exchange='NSE' (or dedupe preferring NSE) and replaces
  the silent except-pass in _compute_all_indicators with a structured
  error counter so future regressions of this category are visible.

  Backfill-side fixes shipped here:
    - _compute_all_indicators: chunk SELECT now reads exchange column,
      dedupes (symbol,date) preferring NSE, replaces silent except-pass.
    - enrich_prices: SELECT now filters exchange='NSE' before groupby.
    - delivery_pct UPDATE now scopes to exchange='NSE' (was over-writing
      BSE rows with NSE delivery numbers — dormant but corrupting).
    - CMP lookups for earnings-yield (2 places): now filter exchange='NSE'.
    - active_syms filter and other date('now') calls: replaced with an
      IST-aware target_iso passed in, so the -7-day window is correct
      regardless of when the runner clock crosses midnight UTC.
"""
import yfinance as yf
import sqlite3
import zipfile
import io
import os
import time
import tempfile
import datetime
from pathlib import Path
from datetime import timedelta

import pandas as pd
import requests
import pytz

try:
    from bse import BSE as BseClient
    BSE_PKG = True
except ImportError:
    BSE_PKG = False
    print("⚠️  pip install bse  — BSE data will be skipped")

import sys

from analysis.figure_check import dividend_yield as _dividend_yield

IST     = pytz.timezone('Asia/Kolkata')
DB_NAME = "market_data.db"
# Accept days as command-line arg: python backfill_history.py 400
# v12.6.1: bumped default 365 → 400 to give the 252-trading-day rolling
# windows in compute_technicals (R2/S2 prior_h) a comfortable headroom.
# 400 calendar days ≈ 275 trading days; prior_h (excluding last 20) ≈ 255
# trading days, so the rolling(252) max computes cleanly without falling
# into the len(h) < 80 fallback branch on stocks with full backfill.
# Other "1-year" references in the codebase deliberately stay at 252
# (trading days) and 365 (calendar days) — those encode the financial
# definition of "52-week", not the data-fetch knob.
DAYS_TO_BACKFILL = int(sys.argv[1]) if len(sys.argv) > 1 else 400

NSE_HEADERS = {
    'User-Agent':    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 (KHTML, like Gecko) '
                     'Chrome/124.0.0.0 Safari/537.36',
    'Referer':       'https://www.nseindia.com/',
    'Accept':        'text/html,application/xhtml+xml,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 1 — DATABASE SCHEMA
# ══════════════════════════════════════════════════════════════════════════════

def init_all_tables(conn):
    c = conn.cursor()

    # ── Core price table (extended) ───────────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS daily_prices (
            symbol        TEXT,
            bse_code      TEXT    DEFAULT '',
            isin          TEXT    DEFAULT '',
            date          TEXT,
            open          REAL    DEFAULT 0,
            high          REAL    DEFAULT 0,
            low           REAL    DEFAULT 0,
            close         REAL    DEFAULT 0,
            prev_close    REAL    DEFAULT 0,
            volume        REAL    DEFAULT 0,
            turnover      REAL    DEFAULT 0,
            delivery_pct  REAL    DEFAULT 0,
            exchange      TEXT    DEFAULT '',
            exchange_tag  TEXT    DEFAULT '',
            day_chg_pct   REAL    DEFAULT 0,
            week_high_52  REAL    DEFAULT 0,
            week_low_52   REAL    DEFAULT 0,
            vol_50d_avg   REAL    DEFAULT 0,
            PRIMARY KEY (symbol, date, exchange)
        )
    """)

    # ── Symbol master ─────────────────────────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS symbol_master (
            symbol        TEXT PRIMARY KEY,
            company_name  TEXT    DEFAULT '',
            sector        TEXT    DEFAULT '',
            industry      TEXT    DEFAULT '',
            cap_category  TEXT    DEFAULT '',
            isin          TEXT    DEFAULT '',
            bse_code      TEXT    DEFAULT '',
            face_value    REAL    DEFAULT 10,
            listing_date  TEXT    DEFAULT '',
            exchange      TEXT    DEFAULT '',
            updated_on    TEXT    DEFAULT ''
        )
    """)

    # ── Technical indicators per symbol (latest row) ──────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS technical_indicators (
            symbol          TEXT,
            date            TEXT,
            sma_20          REAL    DEFAULT 0,
            sma_50          REAL    DEFAULT 0,
            sma_200         REAL    DEFAULT 0,
            ema_12          REAL    DEFAULT 0,
            ema_26          REAL    DEFAULT 0,
            macd            REAL    DEFAULT 0,
            macd_signal     REAL    DEFAULT 0,
            macd_hist       REAL    DEFAULT 0,
            rsi_14          REAL    DEFAULT 0,
            adx             REAL    DEFAULT 0,
            stoch_k         REAL    DEFAULT 0,
            stoch_d         REAL    DEFAULT 0,
            mfi_14          REAL    DEFAULT 0,
            obv             REAL    DEFAULT 0,
            atr_14          REAL    DEFAULT 0,
            vwap            REAL    DEFAULT 0,
            bb_upper        REAL    DEFAULT 0,
            bb_lower        REAL    DEFAULT 0,
            supertrend      TEXT    DEFAULT 'NEUTRAL',
            above_vwap      TEXT    DEFAULT 'NO',
            macd_signal_txt TEXT    DEFAULT 'NEUTRAL',
            obv_signal      TEXT    DEFAULT 'NEUTRAL',
            support1        REAL    DEFAULT 0,
            support2        REAL    DEFAULT 0,
            resist1         REAL    DEFAULT 0,
            resist2         REAL    DEFAULT 0,
            PRIMARY KEY (symbol, date)
        )
    """)

    # ── Weekly momentum ───────────────────────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS weekly_momentum (
            symbol          TEXT,
            date            TEXT,
            chg_2w          REAL    DEFAULT 0,
            chg_4w          REAL    DEFAULT 0,
            chg_6w          REAL    DEFAULT 0,
            chg_8w          REAL    DEFAULT 0,
            vol_spike_50d   REAL    DEFAULT 0,
            beta_90d        REAL    DEFAULT 0,  -- not beta (volatility x 15); no longer read or written
            beta_1y         REAL,               -- v17.23: regression beta, NULL = not known
            PRIMARY KEY (symbol, date)
        )
    """)

    # ── Delivery stats ────────────────────────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS delivery_stats (
            symbol        TEXT,
            date          TEXT,
            delivery_qty  REAL    DEFAULT 0,
            delivery_pct  REAL    DEFAULT 0,
            traded_qty    REAL    DEFAULT 0,
            series        TEXT    DEFAULT 'EQ',
            PRIMARY KEY (symbol, date)
        )
    """)

    # ── Fundamental metrics placeholder ───────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS fundamental_metrics (
            symbol           TEXT,
            date             TEXT,
            pe_ttm           REAL    DEFAULT 0,
            pb               REAL    DEFAULT 0,
            ps               REAL    DEFAULT 0,
            ev_ebitda        REAL    DEFAULT 0,
            peg              REAL    DEFAULT 0,
            pcf              REAL    DEFAULT 0,
            earn_yield       REAL    DEFAULT 0,
            roe              REAL    DEFAULT 0,
            roce             REAL    DEFAULT 0,
            roa              REAL    DEFAULT 0,
            gross_margin     REAL    DEFAULT 0,
            ebitda_margin    REAL    DEFAULT 0,
            net_margin       REAL    DEFAULT 0,
            de_ratio         REAL    DEFAULT 0,
            nd_ebitda        REAL    DEFAULT 0,
            int_coverage     REAL    DEFAULT 0,
            current_ratio    REAL    DEFAULT 0,
            quick_ratio      REAL    DEFAULT 0,
            cash_cr          REAL    DEFAULT 0,
            total_debt_cr    REAL    DEFAULT 0,
            operating_cf_cr  REAL    DEFAULT 0,
            curr_assets_cr   REAL    DEFAULT 0,
            curr_liab_cr     REAL    DEFAULT 0,
            fcf_cr           REAL    DEFAULT 0,
            fcf_yield        REAL    DEFAULT 0,
            ccc_days         REAL    DEFAULT 0,
            div_yield        REAL    DEFAULT 0,
            payout_ratio     REAL    DEFAULT 0,
            capex_rev        REAL    DEFAULT 0,
            rev_cagr_1y      REAL    DEFAULT 0,
            rev_cagr_3y      REAL    DEFAULT 0,
            pat_cagr_1y      REAL    DEFAULT 0,
            pat_cagr_3y      REAL    DEFAULT 0,
            ebitda_cagr_1y   REAL    DEFAULT 0,
            rev_yoy          REAL    DEFAULT 0,
            pat_yoy          REAL    DEFAULT 0,
            q_rev_cr         REAL    DEFAULT 0,
            q_pat_cr         REAL    DEFAULT 0,
            q_ebitda_cr      REAL    DEFAULT 0,
            q_end            TEXT,
            ebitda_ttm_cr    REAL    DEFAULT 0,
            revenue_ttm_cr   REAL    DEFAULT 0,
            npm_q1           REAL    DEFAULT 0,
            npm_q2           REAL    DEFAULT 0,
            npm_q3           REAL    DEFAULT 0,
            margin_expansion INTEGER DEFAULT 0,
            piotroski_f      REAL    DEFAULT 0,
            altman_z         REAL    DEFAULT 0,
            beneish_m        REAL    DEFAULT 0,
            PRIMARY KEY (symbol, date)
        )
    """)

    # ── Shareholding pattern ──────────────────────────────────────────────────
    c.execute("""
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

    # ── Preserved existing tables ─────────────────────────────────────────────
    c.execute("""
        CREATE TABLE IF NOT EXISTS v7_intelligence (
            symbol        TEXT,
            timestamp     TEXT,
            fii_holding   REAL    DEFAULT 0,
            dii_holding   REAL    DEFAULT 0,
            pledge_pct    REAL    DEFAULT 0,
            promoter_pct  REAL    DEFAULT 0,
            total_debt    REAL    DEFAULT 0,
            dio           REAL    DEFAULT 0,
            dso           REAL    DEFAULT 0,
            roe           REAL    DEFAULT 0,
            networth      REAL    DEFAULT 1,
            PRIMARY KEY (symbol, timestamp)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS fo_participant_data (
            date                TEXT,
            client_type         TEXT,
            future_index_long   REAL    DEFAULT 0,
            future_index_short  REAL    DEFAULT 0,
            future_stock_long   REAL    DEFAULT 0,
            future_stock_short  REAL    DEFAULT 0,
            total_long          REAL    DEFAULT 0,
            total_short         REAL    DEFAULT 0,
            net_value           REAL    DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            symbol   TEXT PRIMARY KEY,
            active   INTEGER DEFAULT 1,
            added_on TEXT
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS market_holidays (
            date     TEXT,
            name     TEXT,
            exchange TEXT,
            PRIMARY KEY (date, exchange)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS run_stats (
            run_date          TEXT PRIMARY KEY,
            total_universe    INTEGER DEFAULT 0,
            stage1_passed     INTEGER DEFAULT 0,
            stage2_passed     INTEGER DEFAULT 0,
            stage3_selected   INTEGER DEFAULT 0,
            claude_analysed   INTEGER DEFAULT 0,
            gold_count        INTEGER DEFAULT 0,
            gate_check_result TEXT    DEFAULT '',
            bse_available     INTEGER DEFAULT 0,
            delivery_time     TEXT    DEFAULT ''
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS latest_analysis_results (
            symbol           TEXT PRIMARY KEY,
            date             TEXT,
            composite_score  REAL    DEFAULT 0,
            early_score      REAL    DEFAULT 0,
            spike_score      INTEGER DEFAULT 0,
            storm_score      REAL    DEFAULT 0,
            cfv              REAL    DEFAULT 0,
            mos_pct          REAL    DEFAULT 0,
            verdict          TEXT    DEFAULT '',
            ai_card          TEXT    DEFAULT '',
            analysis_summary TEXT    DEFAULT '',
            allocation_tag   TEXT    DEFAULT ''
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS bulk_deals (
            symbol   TEXT,
            date     TEXT,
            client   TEXT,
            type     TEXT,
            quantity REAL    DEFAULT 0,
            price    REAL    DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS insider_trades (
            symbol TEXT,
            date   TEXT,
            name   TEXT,
            mode   TEXT,
            qty    REAL    DEFAULT 0,
            value  REAL    DEFAULT 0
        )
    """)

    # v12.8 (#14): cache symbols that 404'd from yfinance so we don't re-query
    # them every run. yfinance does per-symbol HTTP calls (no batch in 1.x);
    # each 404 takes ~5-8s vs ~1.5-2.5s for 200, AND yfinance's internal
    # logger prints "HTTP Error 404: ..." adding log noise. Real-world
    # offenders observed in production: TATAMOTORS.NS (renamed in
    # demerger), DHANI.NS (corporate action), ESILVER.BO (delisted).
    # 30-day TTL means corporate actions that eventually propagate to
    # Yahoo's universe will be retried automatically. Composite key on
    # (symbol, suffix) lets us cache .NS-fail-only stocks separately
    # from .BO-fail-only ones.
    c.execute("""
        CREATE TABLE IF NOT EXISTS failed_yfinance_lookups (
            symbol     TEXT NOT NULL,
            suffix     TEXT NOT NULL,
            failed_on  TEXT NOT NULL,
            error_type TEXT DEFAULT '404',
            PRIMARY KEY (symbol, suffix)
        )
    """)

    # ── Migrate existing daily_prices: add new columns if they don't exist ──────
    # This handles the case where daily_prices already exists with the old
    # 14-column schema from data_bridge.py and needs the 4 new columns added.
    existing_dp_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_prices)").fetchall()}
    new_dp_cols = {
        'day_chg_pct':  'REAL DEFAULT 0',
        'week_high_52': 'REAL DEFAULT 0',
        'week_low_52':  'REAL DEFAULT 0',
        'vol_50d_avg':  'REAL DEFAULT 0',
    }
    for col, col_def in new_dp_cols.items():
        if col not in existing_dp_cols:
            conn.execute(f"ALTER TABLE daily_prices ADD COLUMN {col} {col_def}")

    # ── Indexes ───────────────────────────────────────────────────────────────
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_dp_sym_date  ON daily_prices(symbol, date)",
        "CREATE INDEX IF NOT EXISTS idx_dp_date       ON daily_prices(date)",
        "CREATE INDEX IF NOT EXISTS idx_ti_sym_date  ON technical_indicators(symbol, date)",
        "CREATE INDEX IF NOT EXISTS idx_wm_sym_date  ON weekly_momentum(symbol, date)",
        "CREATE INDEX IF NOT EXISTS idx_fm_sym_date  ON fundamental_metrics(symbol, date)",
        "CREATE INDEX IF NOT EXISTS idx_sh_sym_date  ON shareholding(symbol, date)",
        "CREATE INDEX IF NOT EXISTS idx_ds_sym_date  ON delivery_stats(symbol, date)",
    ]:
        c.execute(idx_sql)

    conn.commit()
    print("✅ All tables & indexes initialised")


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 2 — NSE DOWNLOADERS
# ══════════════════════════════════════════════════════════════════════════════


def migrate_db(conn):
    """
    Add any missing columns to existing DB tables.
    Safe to run on every startup — skips columns that already exist.
    SQLite CREATE TABLE only runs once when DB is first created, so new
    columns added to the schema definition never reach old DBs without this.
    """
    # New columns added to fundamental_metrics that old DBs may not have
    new_cols = [
        ("operating_cf_cr",  "REAL DEFAULT 0"),
        ("curr_assets_cr",   "REAL DEFAULT 0"),
        ("curr_liab_cr",     "REAL DEFAULT 0"),
        ("div_yield",        "REAL DEFAULT 0"),
        ("payout_ratio",     "REAL DEFAULT 0"),
        ("rev_yoy",          "REAL DEFAULT 0"),
        ("pat_yoy",          "REAL DEFAULT 0"),
        # v17.26: NULL = the row was written before this version → fetched again
        ("q_end",            "TEXT"),
        ("ebitda_ttm_cr",    "REAL DEFAULT 0"),
        ("revenue_ttm_cr",   "REAL DEFAULT 0"),
    ]
    existing = {r[1] for r in conn.execute(
        "PRAGMA table_info(fundamental_metrics)").fetchall()}
    for col, typedef in new_cols:
        if col not in existing:
            try:
                conn.execute(
                    f"ALTER TABLE fundamental_metrics ADD COLUMN {col} {typedef}")
                print(f"   ✅ DB migration: added fundamental_metrics.{col}")
            except Exception as e:
                print(f"   ⚠️  Migration {col}: {e}")
    conn.commit()

def _nse_session():
    s = requests.Session()
    try:
        s.get("https://www.nseindia.com", headers=NSE_HEADERS, timeout=8)
    except Exception:
        pass
    return s


def download_nse_bhav(date_obj):
    ds_new = date_obj.strftime("%Y%m%d")
    ds_old = date_obj.strftime("%d%m%Y")
    urls = [
        f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ds_new}_F_0000.csv.zip",
        f"https://www1.nseindia.com/content/historical/EQUITIES/{date_obj.year}/"
        f"{date_obj.strftime('%b').upper()}/cm{ds_old}bhav.csv.zip",
    ]
    for url in urls:
        for _ in range(2):
            try:
                r = _nse_session().get(url, headers=NSE_HEADERS, timeout=20)
                if r.status_code == 200 and len(r.content) > 500:
                    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                        csv_files = [f for f in z.namelist() if f.lower().endswith('.csv')]
                        if not csv_files:
                            break
                        df = pd.read_csv(z.open(csv_files[0]))
                    for col in ['SERIES', 'SctySrs']:
                        if col in df.columns:
                            df = df[df[col].str.strip() == 'EQ'].copy()
                            break
                    return df
            except Exception:
                time.sleep(1)
    return None


def download_nse_delivery(date_obj):
    ds = date_obj.strftime("%d%m%Y")
    urls = [
        f"https://nsearchives.nseindia.com/archives/equities/mto/MTO_{ds}.DAT",
        f"https://www1.nseindia.com/archives/equities/mto/MTO_{ds}.DAT",
    ]
    for url in urls:
        try:
            r = _nse_session().get(url, headers=NSE_HEADERS, timeout=15)
            if r.status_code == 200 and len(r.content) > 100:
                lines = r.text.strip().split('\n')
                rows = []
                for line in lines:
                    if not line.startswith('2'):
                        continue
                    parts = line.split(',')
                    if len(parts) >= 6:
                        rows.append({
                            'series':       parts[1].strip(),
                            'symbol':       parts[2].strip(),
                            'traded_qty':   _safe_float(parts[3]),
                            'delivery_qty': _safe_float(parts[4]),
                            'delivery_pct': _safe_float(parts[5]),
                        })
                if rows:
                    return pd.DataFrame(rows)
        except Exception:
            pass
    return None


def _safe_float(s):
    try:
        return float(s.strip())
    except Exception:
        return 0.0


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 3 — BSE DOWNLOADER
#
# DIAGNOSTIC FINDINGS (confirmed by bse_diagnose.py):
#   - All archive ZIP URLs (EQddmmyy_CSV.ZIP) return HTTP 404 — those URLs
#     are dead / never existed for this date range.
#   - The `bse` pip package returns 5015 rows for yesterday ✅
#   - The bse package uses BSE's internal reports API (not archive ZIPs)
#     and handles auth correctly for ALL dates, not just recent ones.
#
# SOLUTION: Use `bse` package exclusively for ALL 400 days.
# ══════════════════════════════════════════════════════════════════════════════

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


def _parse_bse_df(df):
    """Rename + coerce + filter. Always returns clean DataFrame or None."""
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


def download_bse_bhav(date_obj, bse_client, tmp_dir):
    """
    Download BSE bhav copy using the `bse` pip package.
    Works for ALL dates — the package handles BSE auth internally.
    Returns parsed DataFrame or None (holiday / not yet published).
    """
    if not BSE_PKG or bse_client is None:
        return None
    try:
        fp = bse_client.bhavcopyReport(
            date=datetime.datetime.combine(
                date_obj, datetime.datetime.min.time()
            ),
            folder=tmp_dir,
        )
        if fp is None or not Path(fp).exists():
            return None
        df = pd.read_csv(fp)
        try:
            os.remove(fp)
        except Exception:
            pass
        return _parse_bse_df(df)
    except (RuntimeError, FileNotFoundError):
        # RuntimeError  = report not available (holiday / future date)
        # FileNotFoundError = download failed / corrupt file
        return None
    except Exception as e:
        print(f"    ⚠️  BSE error {date_obj}: {type(e).__name__}: {e}")
        return None


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 4 — COLUMN NORMALISER
# ══════════════════════════════════════════════════════════════════════════════

# Priority-ordered column map: first match wins for each target column.
# Using a list of (raw, canonical) pairs so we can apply in priority order
# and avoid duplicate column names when the raw CSV has both TckrSymb and
# FinInstrmId (both would rename to 'symbol', creating two 'symbol' columns).
NSE_COL_PRIORITY = [
    # Symbol — TckrSymb takes priority over FinInstrmId
    ('tckrsymb',      'symbol'),
    ('fininstrmid',   'symbol'),
    ('symbol',        'symbol'),
    # Close
    ('clspric',       'close'),
    ('close_price',   'close'),
    ('close',         'close'),
    # Prev close
    ('prvsclsgpric',  'prev_close'),
    ('prevclose',     'prev_close'),
    ('prev_close',    'prev_close'),
    # Open
    ('opnpric',       'open'),
    ('open_price',    'open'),
    ('open',          'open'),
    # High
    ('hghpric',       'high'),
    ('high_price',    'high'),
    ('high',          'high'),
    # Low
    ('lwpric',        'low'),
    ('low_price',     'low'),
    ('low',           'low'),
    # Volume
    ('ttltradgvol',   'volume'),
    ('tottrdqty',     'volume'),
    ('total_trd_qty', 'volume'),
    # Turnover
    ('ttltrfval',     'turnover'),
    ('tottrdval',     'turnover'),
    # Others
    ('isin',          'isin'),
]


def normalise(df, exchange):
    if df is None or df.empty:
        return None
    df = df.copy()

    # Step 1: lowercase all column names
    df.columns = [str(c).lower().strip().replace(' ', '_') for c in df.columns]

    # Step 2: rename using priority order — first match per target wins.
    # This prevents duplicate columns when raw CSV has e.g. both tckrsymb
    # AND fininstrmid (both map to 'symbol' → would create two 'symbol' cols).
    assigned_targets = set()
    rename_map = {}
    for raw, target in NSE_COL_PRIORITY:
        if raw in df.columns and target not in assigned_targets:
            rename_map[raw] = target
            assigned_targets.add(target)
    df = df.rename(columns=rename_map)

    # Step 3: drop any residual duplicate-named columns (keeps first occurrence)
    df = df.loc[:, ~df.columns.duplicated()]

    # Step 4: check required columns exist
    required = ['symbol', 'open', 'high', 'low', 'close']
    if any(c not in df.columns for c in required):
        return None

    # Step 5: coerce numerics
    for col in ['open', 'high', 'low', 'close', 'prev_close', 'volume', 'turnover']:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
        else:
            df[col] = 0.0

    # Step 6: ensure identity columns exist
    for col in ['isin', 'bse_code']:
        if col not in df.columns:
            df[col] = ''

    # Step 7: clean symbol — guaranteed to be a Series now
    df = df.reset_index(drop=True)
    df['symbol'] = df['symbol'].fillna('').astype(str).str.strip()
    df = df[df['symbol'].str.len() > 0].reset_index(drop=True)
    df = df[df['close'] > 0].reset_index(drop=True)
    df['exchange'] = exchange
    return df


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 5 — TECHNICAL INDICATOR COMPUTATION
# ══════════════════════════════════════════════════════════════════════════════

def compute_rsi(series, period=14):
    delta    = series.diff()
    gain     = delta.clip(lower=0)
    loss     = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs       = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def compute_adx(high, low, close, period=14):
    tr   = pd.concat([high - low,
                      (high - close.shift()).abs(),
                      (low  - close.shift()).abs()], axis=1).max(axis=1)
    up   = high - high.shift()
    dn   = low.shift() - low
    dm_p = up.where((up > dn) & (up > 0), 0.0)
    dm_n = dn.where((dn > up) & (dn > 0), 0.0)
    atr  = tr.ewm(com=period - 1, min_periods=period).mean()
    di_p = 100 * dm_p.ewm(com=period - 1, min_periods=period).mean() / atr.replace(0, 1)
    di_n = 100 * dm_n.ewm(com=period - 1, min_periods=period).mean() / atr.replace(0, 1)
    dx   = 100 * (di_p - di_n).abs() / (di_p + di_n).replace(0, 1)
    return dx.ewm(com=period - 1, min_periods=period).mean()


def compute_historical_atr_series(hist):
    """v15.2: Compute atr_14 at EACH historical date in `hist`.

    Returns a list of dicts: [{'date': 'YYYY-MM-DD', 'atr_14': float}, ...]
    one per row where atr_14 is computable (needs ≥14 prior bars).

    Used by historical_technicals_backfill() to populate the
    technical_indicators table with full historical atr_14 — required
    so the v15.0 regime detection's 252-trading-day baseline query can
    actually produce meaningful values from day 1 rather than waiting
    60-252 days for daily-pipeline accumulation.

    Only emits atr_14 + date — NOT the full TI dict — because:
    (a) Other indicators (RSI, MACD, support1, etc.) are read by the
        pipeline as latest-only; only atr_14 is queried as a historical
        series for the baseline window.
    (b) Storing all 30 TI columns × 400 days × 700 stocks = ~8.4M rows.
        Just atr_14 keeps it to ~280K rows (~3 MB), trivial.
    """
    if hist is None or len(hist) < 15:
        return []
    df = hist.sort_values('date').reset_index(drop=True)
    df = df.dropna(subset=['close', 'high', 'low']).reset_index(drop=True)
    if len(df) < 15:
        return []

    h  = df['high'].astype(float)
    l  = df['low'].astype(float)
    c  = df['close'].astype(float)
    pc = c.shift(1)
    tr = pd.concat([(h - l), (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    atr14 = tr.rolling(14).mean()

    out = []
    for i in range(len(df)):
        atr_v = atr14.iloc[i]
        if pd.notna(atr_v) and atr_v > 0:
            out.append({
                'symbol': None,                    # caller fills in
                'date':   str(df['date'].iloc[i]),
                'atr_14': round(float(atr_v), 2),
            })
    return out


def compute_technicals(hist):
    if hist is None or len(hist) < 20:
        return {}

    # v12.8 (#13 hardening): reset the integer index AFTER sort_values so
    # the post-sort index is guaranteed monotonic regardless of what the
    # caller passed. Pre-v12.8, if the caller's DataFrame rows weren't
    # already date-sorted (e.g., the v12.7 dedup output for stocks with
    # fragmented NSE coverage where BSE rows filled the gaps),
    # sort_values('date') here would scramble the integer index → the
    # later reindex(method='ffill') call would raise
    # "ValueError: index must be monotonic increasing or decreasing"
    # → 494 production stocks silently dropped from technical_indicators.
    # Defense in depth: even if a future caller's preprocessing is broken,
    # this function now produces a clean monotonic index every time.
    df = hist.sort_values('date').reset_index(drop=True)
    df = df.dropna(subset=['close', 'high', 'low']).reset_index(drop=True)

    c  = df['close'].astype(float)
    h  = df['high'].astype(float)
    l  = df['low'].astype(float)
    v  = df['volume'].fillna(0).astype(float)
    n  = len(df)

    sma20   = c.rolling(20).mean()
    sma50   = c.rolling(50).mean()
    sma200  = c.rolling(200).mean()
    ema12   = c.ewm(span=12, adjust=False).mean()
    ema26   = c.ewm(span=26, adjust=False).mean()
    macd_l  = ema12 - ema26
    macd_s  = macd_l.ewm(span=9, adjust=False).mean()
    macd_h  = macd_l - macd_s
    rsi     = compute_rsi(c)
    adx     = compute_adx(h, l, c) if n >= 28 else pd.Series(0.0, index=c.index)
    lo14    = l.rolling(14).min()
    hi14    = h.rolling(14).max()
    stk     = 100 * (c - lo14) / (hi14 - lo14 + 1e-10)
    std     = stk.rolling(3).mean()
    tp      = (h + l + c) / 3
    raw_mf  = tp * v
    pos_mf  = raw_mf.where(tp > tp.shift(), 0).rolling(14).sum()
    neg_mf  = raw_mf.where(tp < tp.shift(), 0).rolling(14).sum()
    mfi     = 100 - (100 / (1 + pos_mf / neg_mf.replace(0, 1e-10)))
    obv     = (v * ((c > c.shift()).astype(float) - (c < c.shift()).astype(float))).cumsum()
    tr      = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr     = tr.ewm(com=13, min_periods=14).mean()
    bb_mid  = c.rolling(20).mean()
    bb_std  = c.rolling(20).std()
    bb_up   = bb_mid + 2 * bb_std
    bb_lo   = bb_mid - 2 * bb_std
    vwap    = (tp * v).rolling(20).sum() / v.rolling(20).sum().replace(0, 1)
    atr14   = tr.rolling(14).mean()
    st_up   = ((h + l) / 2) + 3 * atr14
    st_lo   = ((h + l) / 2) - 3 * atr14
    # Supertrend signal: price vs SMA20 + ATR14 threshold
    # BUY  when close > SMA20 + 0.5*ATR14  (price trending above average)
    # SELL when close < SMA20 - 0.5*ATR14  (price trending below average)
    # NEUTRAL otherwise (consolidation)
    sma20_st   = c.rolling(20).mean()
    supertr    = pd.Series('NEUTRAL', index=c.index)
    _buy_mask  = c > (sma20_st + 0.5 * atr14)
    _sell_mask = c < (sma20_st - 0.5 * atr14)
    supertr[_buy_mask]  = 'BUY'
    supertr[_sell_mask] = 'SELL'
    # v12.4: Resist/Support 1 = short-term swing (20d).
    # Resist/Support 2 = 52-week high/low computed over the bars BEFORE
    # the most recent 20 — so R2/S2 represent the *prior* major ceiling/
    # floor and don't collapse to R1/S1 when a fresh breakout sits inside
    # the last 20 days.
    # Earlier v10.9 logic (rolling(252) over the full series) silently
    # mirrored R1 whenever the 252-day max landed in the last 20 bars;
    # observed in 87.9 % of production rows.
    sup1 = l.rolling(20).min()
    res1 = h.rolling(20).max()
    if len(h) >= 80:                       # need ≥ 60 prior + 20 recent
        prior_l = l.iloc[:-20]
        prior_h = h.iloc[:-20]
        _lb2    = min(252, len(prior_h))
        sup2    = prior_l.rolling(_lb2).min()
        res2    = prior_h.rolling(_lb2).max()
        # Re-index back so .iloc[-1] still picks the latest row in _v(...)
        sup2 = sup2.reindex(l.index, method="ffill")
        res2 = res2.reindex(h.index, method="ffill")
    else:
        # Insufficient history — return NaN so _v(...) falls back to 0
        # and the cell renders as "—" via the standard _g default.
        sup2 = pd.Series([float("nan")] * len(h), index=l.index)
        res2 = pd.Series([float("nan")] * len(h), index=h.index)

    def _v(s):
        val = s.iloc[-1]
        return float(val) if not pd.isna(val) else 0.0

    # v12.6 (#6): if the prior-window max is within 0.5 % of the recent
    # 20-day swing high (i.e., R1 ≈ R2), return NaN for R2 / S2 so the
    # cell renders "—". Audit of v12.5 production showed 86 % of stocks
    # with R1 == R2 — mathematically correct (prior window happens to
    # have the same max as recent) but visually unhelpful: users can't
    # tell which stocks have a meaningful prior ceiling vs which don't.
    # Falling back to "—" honestly signals "no prior ceiling distinct
    # from the recent swing high — treat R1 as both T1 and T2/T3".
    _r1_v, _r2_v = _v(res1), _v(res2)
    _s1_v, _s2_v = _v(sup1), _v(sup2)
    _R2_TOLERANCE = 0.005   # within 0.5 % counts as "indistinct"
    if _r1_v > 0 and _r2_v > 0 and abs(_r1_v - _r2_v) / _r1_v < _R2_TOLERANCE:
        res2 = pd.Series([float("nan")] * len(h), index=h.index)
    if _s1_v > 0 and _s2_v > 0 and abs(_s1_v - _s2_v) / _s1_v < _R2_TOLERANCE:
        sup2 = pd.Series([float("nan")] * len(l), index=l.index)

    lc   = _v(c)
    lv   = _v(vwap)
    mv   = _v(macd_l)
    ms   = _v(macd_s)
    on   = _v(obv)
    o5   = float(obv.iloc[-6]) if n > 6 else on

    return {
        'sma_20':        round(_v(sma20),  2),
        'sma_50':        round(_v(sma50),  2),
        'sma_200':       round(_v(sma200), 2),
        'ema_12':        round(_v(ema12),  2),
        'ema_26':        round(_v(ema26),  2),
        'macd':          round(mv, 4),
        'macd_signal':   round(ms, 4),
        'macd_hist':     round(_v(macd_h), 4),
        'rsi_14':        round(_v(rsi),    2),
        'adx':           round(_v(adx),    2),
        'stoch_k':       round(_v(stk),    2),
        'stoch_d':       round(_v(std),    2),
        'mfi_14':        round(_v(mfi),    2),
        'obv':           round(on, 0),
        'atr_14':        round(_v(atr),    2),
        'vwap':          round(lv if lv > 0 else lc, 2),
        'bb_upper':      round(_v(bb_up),  2),
        'bb_lower':      round(_v(bb_lo),  2),
        'supertrend':    str(supertr.iloc[-1]),
        'above_vwap':    'YES' if lc > lv else 'NO',
        'macd_signal_txt': 'BUY' if mv > ms else ('SELL' if mv < ms else 'NEUTRAL'),
        'obv_signal':    'RISING' if on > o5 else 'FALLING',
        'support1':      round(_v(sup1), 2),
        'support2':      round(_v(sup2), 2),
        'resist1':       round(_v(res1), 2),
        'resist2':       round(_v(res2), 2),
    }


def compute_weekly_momentum(hist, market=None):
    """`market` = daily market returns by date (analysis.market_beta). beta_1y is
    None when it cannot be computed — never 0 or a volatility figure (v17.23)."""
    if hist is None or len(hist) < 11:
        return {'chg_2w': 0, 'chg_4w': 0, 'chg_6w': 0, 'chg_8w': 0,
                'vol_spike_50d': 0, 'beta_1y': None}
    df   = hist.sort_values('date')
    curr = float(df['close'].iloc[-1])

    def _chg(n):
        if len(df) >= n:
            base = float(df['close'].iloc[-n])
            return round((curr - base) / base * 100, 2) if base > 0 else 0
        return 0

    vol_now  = float(df['volume'].iloc[-1])
    vol_50d  = df['volume'].tail(50).mean()
    spike    = round(vol_now / vol_50d, 2) if vol_50d > 0 else 0
    from analysis.market_beta import compute_beta
    beta     = compute_beta(df['date'], df['close'], market)

    return {
        'chg_2w':       _chg(11),
        'chg_4w':       _chg(21),
        'chg_6w':       _chg(31),
        'chg_8w':       _chg(41),
        'vol_spike_50d': spike,
        'beta_1y':      beta,
    }


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 6 — SAFE UPSERT
# ══════════════════════════════════════════════════════════════════════════════

def upsert(df, table, conn):
    """
    Insert df rows into table, matching only columns that exist in both.
    Uses explicit column list (not SELECT *) so partial-column inserts
    work correctly when df has fewer columns than the table.
    """
    if df is None or df.empty:
        return
    try:
        cur = conn.execute(f"PRAGMA table_info({table})")
        table_cols = [r[1] for r in cur.fetchall()]
        if not table_cols:
            return
        keep = [c for c in table_cols if c in df.columns]
        if not keep:
            return
        df = df[keep].reset_index(drop=True)
        tmp = f"_tmp_{table}"
        df.to_sql(tmp, conn, if_exists='replace', index=False)
        # Use explicit column list — prevents "N columns but M values" error
        # when df has fewer columns than the destination table
        col_list = ", ".join(keep)
        conn.execute(
            f"INSERT OR REPLACE INTO {table} ({col_list}) "
            f"SELECT {col_list} FROM {tmp}"
        )
        conn.execute(f"DROP TABLE IF EXISTS {tmp}")
        conn.commit()
    except Exception as e:
        print(f"    ⚠️  upsert({table}): {e}")


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 7 — PRICE ENRICHMENT (52w + day_chg + vol_50d)
# ══════════════════════════════════════════════════════════════════════════════

def enrich_prices(conn, date_iso):
    try:
        # v12.7 (#3 FIX): filter exchange='NSE' before groupby('symbol').
        # Pre-fix, dual-listed stocks had 2× rows interleaved on each date,
        # so grp.tail(252) was effectively the last 126 trading days
        # (mix of NSE+BSE rows). The values written to daily_prices
        # week_high_52 / week_low_52 / vol_50d_avg were half-period for
        # the picked exchange row and stale (never written) for the other.
        # Master_funnel reads these via its own NSE-filtered SQL so the
        # user-facing Excel was unaffected pre-fix, but the DB columns
        # were wrong for any future consumer.
        df = pd.read_sql(
            "SELECT symbol, exchange, date, high, low, close, prev_close, volume "
            "FROM daily_prices WHERE date <= ? AND exchange='NSE' "
            "ORDER BY symbol, date",
            conn, params=(date_iso,)
        )
        if df.empty:
            return

        updates = []
        for sym, grp in df.groupby('symbol'):
            grp     = grp.sort_values('date')
            latest  = grp[grp['date'] == date_iso]
            if latest.empty:
                continue
            latest   = latest.iloc[0]
            close    = float(latest['close'])
            pclose   = float(latest['prev_close'])
            day_chg  = round((close - pclose) / pclose * 100, 2) if pclose > 0 else 0
            last_252 = grp.tail(252)
            h52      = round(float(last_252['high'].max()), 2)
            l52      = round(float(last_252['low'].min()),  2)
            vol50    = round(float(grp.tail(50)['volume'].mean()), 0)
            updates.append((day_chg, h52, l52, vol50, sym, date_iso, latest['exchange']))

        if updates:
            conn.executemany(
                "UPDATE daily_prices SET day_chg_pct=?, week_high_52=?, "
                "week_low_52=?, vol_50d_avg=? "
                "WHERE symbol=? AND date=? AND exchange=?",
                updates
            )
            conn.commit()
    except Exception as e:
        print(f"    ⚠️  enrich_prices: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 8 — MAIN BACKFILL LOOP
# ══════════════════════════════════════════════════════════════════════════════

def run_backfill():
    print(f"\n🚀  {DAYS_TO_BACKFILL}-day backfill → {DB_NAME}\n")

    conn = sqlite3.connect(DB_NAME)
    init_all_tables(conn)
    migrate_db(conn)   # add any new columns to existing DB

    today  = datetime.datetime.now(IST).date()
    stats  = dict(nse_ok=0, nse_fail=0, bse_ok=0, bse_fail=0,
                  deliv_ok=0, deliv_fail=0)

    tmp_dir    = tempfile.mkdtemp(prefix="bse_bhav_")
    bse_client = BseClient(download_folder=tmp_dir) if BSE_PKG else None

    try:
        for i in range(DAYS_TO_BACKFILL, 0, -1):
            target   = today - timedelta(days=i)
            if target.weekday() in (5, 6):
                continue
            date_iso = target.strftime("%Y-%m-%d")
            print(f"📅 {date_iso} | ", end="", flush=True)

            # ── NSE bhav ─────────────────────────────────────────────────────
            nse_raw = download_nse_bhav(target)
            nse_df  = normalise(nse_raw, 'NSE') if nse_raw is not None else None
            if nse_df is not None:
                nse_df['date'] = date_iso
                upsert(nse_df, 'daily_prices', conn)
                # Seed symbol_master (ignore if already exists)
                sm_rows = nse_df[['symbol','isin','exchange']].drop_duplicates()
                conn.executemany(
                    "INSERT OR IGNORE INTO symbol_master "
                    "(symbol, isin, exchange, updated_on) VALUES (?,?,?,?)",
                    [(str(row['symbol']), str(row['isin']),
                      str(row['exchange']), date_iso)
                     for _, row in sm_rows.iterrows()]
                )
                conn.commit()
                print(f"NSE✅({len(nse_df)}) ", end="", flush=True)
                stats['nse_ok'] += 1
            else:
                print("NSE❌ ", end="", flush=True)
                stats['nse_fail'] += 1

            # ── BSE bhav ─────────────────────────────────────────────────────
            if bse_client:
                bse_raw = download_bse_bhav(target, bse_client, tmp_dir)
                bse_df  = normalise(bse_raw, 'BSE') if bse_raw is not None else None
                if bse_df is not None:
                    bse_df['date'] = date_iso
                    upsert(bse_df, 'daily_prices', conn)
                    if 'bse_code' in bse_df.columns:
                        for _, row in bse_df[bse_df['bse_code'] != ''][['symbol','bse_code']].drop_duplicates().iterrows():
                            conn.execute(
                                "UPDATE symbol_master SET bse_code=? WHERE symbol=?",
                                (str(row['bse_code']), row['symbol'])
                            )
                        conn.commit()
                    print(f"BSE✅({len(bse_df)}) ", end="", flush=True)
                    stats['bse_ok'] += 1
                else:
                    print("BSE❌ ", end="", flush=True)
                    stats['bse_fail'] += 1
            else:
                print("BSE⏭️  ", end="", flush=True)

            # ── NSE Delivery ──────────────────────────────────────────────────
            deliv = download_nse_delivery(target)
            if deliv is not None and not deliv.empty:
                deliv['date'] = date_iso
                upsert(deliv, 'delivery_stats', conn)
                # v12.7 (#4 FIX): Reflect delivery_pct into daily_prices —
                # but ONLY into NSE-tagged rows. Pre-fix, this UPDATE had
                # no exchange filter, so for dual-listed symbols it also
                # over-wrote the BSE row's delivery_pct with the NSE
                # delivery number (BSE has its own separate convention).
                # The corruption was dormant — no downstream consumer
                # reads daily_prices.delivery_pct for BSE rows — but it
                # silently broke the BSE side of the price store and
                # would have surfaced the moment any future code path
                # filtered exchange='BSE' for delivery analytics.
                updates = [
                    (float(row['delivery_pct']), row['symbol'], date_iso)
                    for _, row in deliv[['symbol','delivery_pct']].iterrows()
                ]
                conn.executemany(
                    "UPDATE daily_prices SET delivery_pct=? "
                    "WHERE symbol=? AND date=? AND exchange='NSE'",
                    updates
                )
                conn.commit()
                print(f"Deliv✅({len(deliv)}) ", end="", flush=True)
                stats['deliv_ok'] += 1
            else:
                stats['deliv_fail'] += 1

            # ── Enrich 52w / day_chg / vol50d ────────────────────────────────
            enrich_prices(conn, date_iso)

            print("", flush=True)
            time.sleep(1.2)

    finally:
        if bse_client:
            try:
                bse_client.__exit__(None, None, None)
            except Exception:
                pass
        try:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass

    # ── Post-backfill: compute technicals + weekly momentum ──────────────────
    print("\n🔧 Computing technical indicators & weekly momentum for all symbols...")
    _compute_all_indicators(conn)

    # ── Section 10: Fetch NSE fundamentals — tiered symbol selection ──────────
    # Tier 1: top 100 by turnover → guaranteed to cover large/mid caps
    # Tier 2: close>₹50 AND delivery>40% → quality small/micro caps
    #         (high institutional delivery = genuine interest, not penny junk)
    # Combined ~200 symbols at ~1.5s each = ~5 min total.
    # This mirrors Stage 3's MAX_SMALL_MICRO=65 intent without excluding quality
    # small/micro caps that have strong BS and high institutional delivery.
    print("\n🏦 Fetching NSE fundamentals (large/mid + quality small/micro)...")
    try:
        stage3_syms = pd.read_sql(
            """
            WITH base AS (
                SELECT
                    symbol,
                    AVG(close)        AS avg_close,
                    AVG(delivery_pct) AS avg_deliv,
                    COUNT(*)          AS days_traded,
                    SUM(turnover)     AS total_turnover
                FROM daily_prices
                WHERE exchange = 'NSE'
                  AND close > 10
                  AND delivery_pct > 20
                GROUP BY symbol
                HAVING days_traded >= 10
            ),
            tier1 AS (
                SELECT symbol, 1 AS tier FROM base
                ORDER BY total_turnover DESC LIMIT 100
            ),
            tier2 AS (
                SELECT symbol, 2 AS tier FROM base
                WHERE avg_close > 50
                  AND avg_deliv > 40
                  AND symbol NOT IN (SELECT symbol FROM tier1)
                ORDER BY avg_deliv DESC, total_turnover DESC LIMIT 100
            )
            SELECT symbol FROM tier1
            UNION ALL
            SELECT symbol FROM tier2
            """,
            conn
        )['symbol'].tolist()
        print(f"   {len(stage3_syms)} symbols selected "
              f"(top-100 by turnover + quality small/micro by delivery)")
        fetch_nse_fundamentals(conn, stage3_syms, max_symbols=200)
    except Exception as e:
        print(f"   ⚠️  Fundamentals fetch warning: {e}")

    conn.close()

    print("\n" + "─" * 60)
    print(f"✅ NSE    : {stats['nse_ok']} days  |  {stats['nse_fail']} failed")
    print(f"✅ BSE    : {stats['bse_ok']} days  |  {stats['bse_fail']} failed")
    print(f"✅ Delivery: {stats['deliv_ok']} days  |  {stats['deliv_fail']} failed")
    print(f"📦 Saved → {DB_NAME}")
    print("─" * 60)


# ══════════════════════════════════════════════════════════════════════════════
# SECTION 9 — POST-BACKFILL INDICATORS
# ══════════════════════════════════════════════════════════════════════════════

def _active_symbols(conn):
    """Symbols that traded in the 7 days up to the newest stored bar.

    Returns (active_symbols, n_stored_symbols, anchor_date). A stock not traded
    in the last 7 days has volume=0 today and is dropped at Stage 1 Gate F3
    before technicals are ever read, so computing them is wasted work.

    v12.7 (#10 FIX): the window is pinned to MAX(date) in the DB, not SQLite's
    date('now') (UTC on GitHub Actions), so it follows the data, not the clock.
    v17.22.5: n_stored_symbols is counted from the DB. The log used to print
    8,711 − active (a fixed number in the code) as "N+ inactive/delisted
    skipped", which was not a count of anything.
    """
    _max_date_row = conn.execute(
        "SELECT MAX(date) FROM daily_prices"
    ).fetchone()
    _anchor_date = _max_date_row[0] if _max_date_row and _max_date_row[0] else None
    if not _anchor_date:
        return [], 0, None          # empty DB — nothing to compute
    active_syms = pd.read_sql(
        "SELECT DISTINCT symbol FROM daily_prices "
        "WHERE date >= date(?, '-7 days') ORDER BY symbol",
        conn, params=(_anchor_date,)
    )['symbol'].tolist()
    n_all = conn.execute(
        "SELECT COUNT(DISTINCT symbol) FROM daily_prices"
    ).fetchone()[0] or 0
    return active_syms, int(n_all), _anchor_date


def _compute_all_indicators(conn):
    # ── Step 1: Active symbols only (traded in last 7 days of DB data) ───────
    # Processing every stored symbol one-by-one is very slow; only the ones
    # that traded in the last 7 days of data can reach the funnel
    # (_active_symbols — 6,308 symbols on 26-Nov-2026).
    active_syms, _n_stored, _anchor_date = _active_symbols(conn)

    total   = len(active_syms)
    skipped = max(0, _n_stored - total)
    print(f"   {total} active symbols to process (traded in the 7 days to "
          f"{_anchor_date or '—'} — {skipped} of {_n_stored} stored symbols "
          f"not traded, skipped)...",
          flush=True)

    ti_rows   = []
    ti_hist_rows = []   # v15.2: historical atr_14 per (symbol, date)
    wm_rows   = []
    processed = 0

    # ── Step 2: Chunked bulk reads (500 symbols per chunk) ────────────────────
    # 1 DB query per 500 symbols instead of 1 query per symbol.
    # ~6,300 / 500 = ~13 queries instead of one per symbol.
    # RAM per chunk: 500 syms × 250 days × ~60 bytes ≈ 12 MB
    # — well within GitHub Actions 7 GB free tier limit.
    # DataFrame is deleted after each chunk to keep memory flat.
    CHUNK  = 500
    chunks = [active_syms[i: i + CHUNK] for i in range(0, total, CHUNK)]

    # v12.7 (#1, #2 FIX): dual-listed stocks have rows on BOTH 'NSE' and
    # 'BSE' exchange tags in daily_prices (PK is symbol,date,exchange).
    # Pre-fix the chunk SELECT had no exchange filter, so groupby('symbol')
    # yielded one group with 2× rows per date. Two failures resulted:
    #   #1 compute_technicals raised "ValueError: index must be monotonic
    #      increasing or decreasing" at the v12.4-introduced reindex(method=
    #      'ffill') call in the prior_h branch (post-sort_values('date'),
    #      duplicate dates produce a non-monotonic integer index that
    #      reindex(ffill) refuses). Caught by the silent except → row
    #      missing from technical_indicators. 95 of 99 funnel stocks
    #      affected in v12.6.1 production (DUAL_LISTED tag).
    #   #2 compute_weekly_momentum's iloc[-11/21/31/41] / tail(50) / tail(90)
    #      walked back N rows, not N trading days — half-period values
    #      written to weekly_momentum.
    # Same root cause for both. Fix: dedupe (symbol, date) preferring NSE
    # rows. Falls through cleanly for NSE_ONLY (no BSE rows to drop),
    # BSE_ONLY (no NSE rows → BSE row kept), and DUAL_LISTED (NSE row
    # wins, BSE row dropped).
    # Also replace the silent except: pass with a structured counter so
    # future regressions of this category are visible in the run log.
    _ti_errors = 0
    _ti_err_samples = []

    # v17.23: real beta needs the market's daily returns (loaded once).
    from analysis.market_beta import ensure_column, load_market_returns
    ensure_column(conn)
    _mkt, _mkt_src = load_market_returns(conn)

    for chunk_syms in chunks:
        placeholders = ",".join(["?"] * len(chunk_syms))
        chunk_hist = pd.read_sql(
            f"SELECT symbol, exchange, date, open, high, low, close, volume "
            f"FROM daily_prices "
            f"WHERE symbol IN ({placeholders}) "
            f"ORDER BY symbol, date ASC",
            conn, params=chunk_syms
        )

        # Dedupe (symbol,date) preferring NSE. NSE_SME and BSE_SME tagged
        # exchanges deduped the same way (they don't dual-list with main
        # board, so no real impact, just code uniformity).
        if not chunk_hist.empty:
            chunk_hist['_exch_pref'] = (chunk_hist['exchange'] != 'NSE').astype(int)
            # v12.8 (#13): The .sort_values(['symbol','date']) AT THE END is
            # critical. v12.7's dedup sorted by (symbol, _exch_pref, date)
            # for the dedup key, which clusters all NSE rows first then all
            # BSE rows. For stocks where NSE bhavcopy was missing on some
            # dates (typical: ~13 days/year due to NSE site outages on
            # holidays-by-error like 2025-03-31, 2025-04-10/14/18, etc.),
            # BSE rows fill those dates. Pre-v12.8, post-dedup order was
            # NSE-NSE-…-NSE-BSE-BSE (BSE rows clustered at end with
            # scattered dates). compute_technicals' internal
            # df.sort_values('date') then produced a non-monotonic
            # integer index → reindex(method='ffill') raised
            # "ValueError: index must be monotonic increasing or
            # decreasing" → swallowed by the per-symbol try/except →
            # 494 stocks silently dropped from technical_indicators in
            # v12.7 production. The trailing sort_values(['symbol','date'])
            # makes each per-symbol slice already date-ordered, so
            # compute_technicals' internal sort is a no-op and the index
            # stays monotonic.
            chunk_hist = (chunk_hist
                          .sort_values(['symbol', '_exch_pref', 'date'])
                          .drop_duplicates(['symbol', 'date'], keep='first')
                          .drop(columns=['_exch_pref'])
                          .sort_values(['symbol', 'date'])
                          .reset_index(drop=True))

        for sym, hist in chunk_hist.groupby('symbol', sort=False):
            try:
                hist = hist.reset_index(drop=True)
                if len(hist) < 5:
                    continue

                latest_date = hist['date'].iloc[-1]

                ti = compute_technicals(hist)
                if ti:
                    ti['symbol'] = sym
                    ti['date']   = latest_date
                    ti_rows.append(ti)

                # v15.2: Also produce historical atr_14 series for this symbol.
                # Each date gets its own row in technical_indicators with just
                # symbol/date/atr_14 populated. Used by regime detection's
                # 252-trading-day baseline query in master_funnel.py:1431.
                # Other TI columns stay at their default (0) for historical
                # rows — only the latest-date row has the full TI snapshot.
                atr_series = compute_historical_atr_series(hist)
                for row in atr_series:
                    # Skip the latest_date row — full TI row already added
                    # above; let upsert merge cleanly without overwriting.
                    if row['date'] == latest_date:
                        continue
                    row['symbol'] = sym
                    ti_hist_rows.append(row)

                wm = compute_weekly_momentum(hist, _mkt)
                wm['symbol'] = sym
                wm['date']   = latest_date
                wm_rows.append(wm)

            except Exception as _ti_e:
                # v12.7: surface (don't swallow) — keep loop going, but
                # remember the failure so the user sees a count + first
                # 3 examples in the run log. A spike in this counter is
                # the canary for "something upstream changed shape."
                _ti_errors += 1
                if len(_ti_err_samples) < 3:
                    _ti_err_samples.append(
                        f"{sym}: {type(_ti_e).__name__}: {str(_ti_e)[:80]}"
                    )

            processed += 1
            if processed % 250 == 0:
                print(f"   ... {processed}/{total}", flush=True)

        # Release chunk from memory immediately after processing
        del chunk_hist

    if _ti_errors > 0:
        print(f"   ⚠️  compute_technicals: {_ti_errors} symbols failed "
              f"(swallowed pre-v12.7). First 3: {'; '.join(_ti_err_samples)}")

    if ti_rows:
        upsert(pd.DataFrame(ti_rows), 'technical_indicators', conn)
        print(f"   ✅ technical_indicators: {len(ti_rows)} rows")

    # v15.2: Historical atr_14 backfill — one row per (symbol, historical_date).
    # Required so regime detection's 252-trading-day baseline query
    # (master_funnel.py:1431) produces meaningful values from day 1.
    # Pre-v15.2: technical_indicators had 1 latest row per symbol → baseline
    # always equaled current ATR → ratio=1.0 → always NEUTRAL regime.
    # Post-v15.2: full historical series, regime starts producing
    # HIGH/NEUTRAL/LOW classifications from the first pipeline run.
    if ti_hist_rows:
        upsert(pd.DataFrame(ti_hist_rows), 'technical_indicators', conn)
        print(f"   ✅ technical_indicators (historical atr_14): "
              f"{len(ti_hist_rows)} rows")

    if wm_rows:
        upsert(pd.DataFrame(wm_rows), 'weekly_momentum', conn)
        print(f"   ✅ weekly_momentum: {len(wm_rows)} rows")
        _b = [w['beta_1y'] for w in wm_rows if w.get('beta_1y') is not None]
        print(f"   ✅ beta: {len(_b)} of {len(wm_rows)} symbols vs {_mkt_src}"
              + (f" · median {sorted(_b)[len(_b)//2]:.2f} · below 0.8: "
                 f"{sum(b < 0.8 for b in _b) / len(_b) * 100:.0f} %" if _b else ""))



# ══════════════════════════════════════════════════════════════════════════════
# SECTION 10 — NSE FUNDAMENTALS FETCH (free, no API key)
# Fetches: companyName, sector, PE, EPS, 52w H/L, marketCap,
#          promoter%, pledge%, FII%, DII% for all symbols
# Runs once per symbol — skips if updated within 7 days
# ══════════════════════════════════════════════════════════════════════════════

def _make_nse_session():
    """
    Create a session that bypasses NSE's Akamai bot detection.
    Tries cloudscraper first (handles JS challenges), falls back to requests.
    GitHub Actions IPs are blocked by NSE's JSON API with plain requests.
    """
    # Try cloudscraper — already in requirements.txt, handles Akamai/Cloudflare
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        # Warm up with homepage to get cookies
        try:
            scraper.get("https://www.nseindia.com", headers=NSE_HEADERS, timeout=12)
        except Exception:
            pass
        return scraper, "cloudscraper"
    except ImportError:
        pass

    # Fallback: plain requests with full headers
    session = requests.Session()
    session.headers.update({
        'User-Agent':      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                           'AppleWebKit/537.36 (KHTML, like Gecko) '
                           'Chrome/124.0.0.0 Safari/537.36',
        'Accept':          'application/json, text/plain, */*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection':      'keep-alive',
        'Referer':         'https://www.nseindia.com/',
        'Origin':          'https://www.nseindia.com',
        'sec-ch-ua':       '"Chromium";v="124", "Google Chrome";v="124"',
        'sec-ch-ua-mobile':'?0',
        'sec-ch-ua-platform': '"Windows"',
        'Sec-Fetch-Dest':  'empty',
        'Sec-Fetch-Mode':  'cors',
        'Sec-Fetch-Site':  'same-origin',
        'X-Requested-With':'XMLHttpRequest',
    })
    try:
        session.get("https://www.nseindia.com", timeout=10)
        time.sleep(1)
        session.get("https://www.nseindia.com/market-data/live-equity-market", timeout=10)
        time.sleep(0.5)
    except Exception:
        pass
    return session, "requests"


def _fetch_equity_master() -> dict:
    """
    Download NSE EQUITY_L.csv — static file, no bot protection.
    Returns {symbol: company_name} for all listed NSE stocks.
    Works reliably on GitHub Actions (no Akamai, no session needed).
    """
    url = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
    try:
        r = requests.get(url, headers=NSE_HEADERS, timeout=20)
        if r.status_code == 200 and len(r.content) > 1000:
            import io
            df = pd.read_csv(io.StringIO(r.text))
            # Columns: SYMBOL, NAME OF COMPANY, SERIES, DATE OF LISTING, ...
            sym_col  = next((c for c in df.columns if 'SYMBOL' in c.upper()), None)
            name_col = next((c for c in df.columns if 'NAME' in c.upper()), None)
            if sym_col and name_col:
                return dict(zip(
                    df[sym_col].str.strip(),
                    df[name_col].str.strip()
                ))
    except Exception as e:
        print(f"   ⚠️  EQUITY_L.csv fetch failed: {e}")
    return {}


def _nse_quote(symbol: str, session) -> dict:
    """Fetch equity quote from NSE API using bot-bypass session."""
    try:
        url = f"https://www.nseindia.com/api/quote-equity?symbol={symbol}"
        r = session.get(url, timeout=12)
        if r.status_code != 200:
            return {}
        d = r.json()
        info  = d.get("info", {})
        quote = d.get("priceInfo", {})
        meta  = d.get("metadata", {})
        wk52  = quote.get("weekHighLow", {})
        return {
            "company_name": info.get("companyName", ""),
            "sector":       info.get("industry", ""),
            "isin":         info.get("isin", ""),
            "face_value":   float(meta.get("pdFaceValue", 10) or 10),
            "pe":           float(quote.get("pdSymbolPe") or 0),
            "eps":          float(quote.get("eps") or 0),
            "pb":           float(quote.get("pb") or 0),
            "high_52w":     float(wk52.get("max") or 0),
            "low_52w":      float(wk52.get("min") or 0),
            "mcap_cr":      float(d.get("securityInfo", {}).get("totalMcap") or 0) / 1e7,
        }
    except Exception:
        return {}


def _consecutive_filings(rows):
    """(newest filing, the filing one quarter earlier, their as-on dates).

    v17.24: matched on NSE's own as-on date ("date": "30-JUN-2026"), not on the
    position in the list. A company can file twice for one quarter (a revision)
    or off-quarter (after a merger), and the second row was then taken for the
    previous quarter. Rows for the same date keep NSE's order (newest broadcast
    first). Without a dated pair 80-100 days apart there is no prior filing."""
    def _d(rec):
        try:
            return datetime.datetime.strptime(str(rec.get("date") or "").strip().title(), "%d-%b-%Y").date()
        except ValueError:
            return None
    dated = sorted(((_d(r), r) for r in rows if _d(r)), key=lambda x: x[0], reverse=True)
    if not dated:
        return rows[0] or {}, {}, None, None
    d0, latest = dated[0]
    for d1, rec in dated[1:]:
        if 80 <= (d0 - d1).days <= 100:
            return latest, rec, d0, d1
    return latest, {}, d0, None


def _nse_shareholding(symbol: str, session) -> dict:
    """Fetch shareholding pattern from NSE (corporate-share-holdings-master
    since v17.13.3; the corp-info API described below is retired).

    v13.0: now reads BOTH the latest quarter (index 0) AND the prior
    quarter (index 1) from `shareholdingPatterns.data` to compute
    quarter-over-quarter deltas (Pro QoQ Δ, FII QoQ Δ, DII QoQ Δ).
    The deltas were previously hardcoded to 0.0 from the yfinance pass
    because that source can't supply real QoQ. NSE's corp-info JSON
    already includes 2-4 quarters of history in a single call, so
    extending the parse adds zero new API calls.
    """
    try:
        # v17.13.3: corp-info is 404 (retired). The live endpoint is
        # corporate-share-holdings-master: a list of filings, newest first,
        # each carrying promoter (pr_and_prgrp) and public (public_val) %.
        # NOTE: NSE no longer exposes FII/DII as separate free fields — only
        # promoter vs public. fii_pct/dii_pct stay 0 (rendered as —) rather
        # than being fabricated from the public bucket.
        url = f"https://www.nseindia.com/api/corporate-share-holdings-master?index=equities&symbol={symbol}"
        # v17.13.1: carry browser/XHR headers on the API call itself (the
        # session warm-up alone is not enough — NSE checks each request).
        r = session.get(url, timeout=12, headers={
            "User-Agent": NSE_HEADERS["User-Agent"],
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"https://www.nseindia.com/get-quotes/equity?symbol={symbol}",
            "X-Requested-With": "XMLHttpRequest",
        })
        if r.status_code != 200:
            return {}
        d = r.json()
        # v17.13.3: live shape is a top-level LIST of filings (newest first),
        # not the old {"shareholdingPatterns": {"data": [...]}} wrapper.
        if isinstance(d, list):
            sh_rows = [x for x in d if isinstance(x, dict)]
        elif isinstance(d, dict):
            sh_rows = (d.get("shareholdingPatterns") or {}).get("data") or []
        else:
            sh_rows = []
        if not sh_rows:
            return {}

        latest, prior, as_on, prior_as_on = _consecutive_filings(sh_rows)

        def _f(rec, *keys):
            for k in keys:
                v = rec.get(k)
                if v in (None, "", "—"):
                    continue
                try:
                    return float(str(v).replace(",", "").strip())
                except (ValueError, TypeError):
                    continue
            return 0.0

        # v17.13.3: live field names. pr_and_prgrp = promoter %, public_val =
        # everyone else. fii/dii are NOT separately exposed by NSE's free API
        # any more (the old fiisTotal/diisTotal came from the retired corp-info
        # endpoint). They stay 0 -> rendered — . Never derive them from public.
        out = {
            "promoter_pct": _f(latest, "pr_and_prgrp", "promoterAndPromoterGroupTotal"),
            "fii_pct":      _f(latest, "fiisTotal"),          # 0 on live API
            "dii_pct":      _f(latest, "diisTotal"),          # 0 on live API
            "public_float": _f(latest, "public_val", "publicTotal"),
        }

        if as_on:
            out["as_on"] = as_on.isoformat()
        if prior_as_on:
            out["prior_as_on"] = prior_as_on.isoformat()

        # v13.0: QoQ deltas — only compute when prior quarter is fully
        # populated (not zero — zero would falsely yield a huge delta).
        if prior:
            p_promo = _f(prior, "pr_and_prgrp", "promoterAndPromoterGroupTotal")   # v17.13.3
            p_fii   = _f(prior, "fiisTotal")
            p_dii   = _f(prior, "diisTotal")
            if p_promo > 0:
                out["promoter_qoq"] = round(out["promoter_pct"] - p_promo, 2)
            if p_fii > 0:
                out["fii_qoq"]      = round(out["fii_pct"]      - p_fii,   2)
            if p_dii > 0:
                out["dii_qoq"]      = round(out["dii_pct"]      - p_dii,   2)

        return out
    except Exception:
        return {}


def _latest_quarter(frame, rev, pat, ebitda) -> dict:
    """The newest quarter in a Yahoo quarterly statement (columns newest first):
    q_rev / q_pat / q_ebitda in ₹ Crore, q_end = its last day, and rev_yoy /
    pat_yoy against the same quarter a year before, when the statement has it
    and that base is positive. rev / pat / ebitda read one column by position."""
    import pandas as _pd
    ends = [_pd.Timestamp(c) for c in frame.columns]
    out = {}
    r0, p0, e0 = rev(0), pat(0), ebitda(0)
    if r0 > 0 or p0 != 0:
        out["q_end"] = ends[0].date().isoformat()
    if r0 > 0:
        out["q_rev"] = round(r0 / 1e7, 2)
    if p0 != 0:
        out["q_pat"] = round(p0 / 1e7, 2)
    if e0 != 0:
        out["q_ebitda"] = round(e0 / 1e7, 2)
    ago = next((i for i, e in enumerate(ends) if abs((ends[0] - e).days - 365) <= 20), None)
    if ago:
        for key, now, base in (("rev_yoy", r0, rev(ago)), ("pat_yoy", p0, pat(ago))):
            if now != 0 and base > 0:
                out[key] = max(-500.0, min(500.0, round((now / base - 1) * 100, 2)))
    return out


def _fetch_nse_index_sectors() -> dict:
    """
    Download NSE index constituent CSVs to get sector/industry for ~1000 stocks.
    These are static files on NSE archives — no bot protection, works on GitHub Actions.
    Returns {symbol: industry}
    """
    urls = [
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
        "https://archives.nseindia.com/content/indices/ind_niftymidcap150list.csv",
        "https://archives.nseindia.com/content/indices/ind_niftysmallcap250list.csv",
        "https://archives.nseindia.com/content/indices/ind_niftymicrocap250_list.csv",
    ]
    result = {}
    for url in urls:
        try:
            r = requests.get(url, headers=NSE_HEADERS, timeout=15)
            if r.status_code == 200 and len(r.content) > 100:
                import io
                df = pd.read_csv(io.StringIO(r.text))
                sym_col = next((c for c in df.columns if 'symbol' in c.lower()), None)
                ind_col = next((c for c in df.columns if 'industry' in c.lower() or 'sector' in c.lower()), None)
                if sym_col and ind_col:
                    for _, row in df.iterrows():
                        s = str(row[sym_col]).strip()
                        ind = str(row[ind_col]).strip()
                        if s and ind and s not in result:
                            result[s] = ind
        except Exception:
            pass
    return result


# ────────────────────────────────────────────────────────────────────────────
# v12.8 (#14): yfinance 404-cache helpers + noisy-logger silencing.
# Real-world offenders in production logs: TATAMOTORS.NS (demerger rename),
# DHANI.NS (corporate action), ESILVER.BO (delisted). Each 404 takes
# ~5-8s of wall-clock (vs ~1.5-2.5s for a 200). Skipping known-bad symbols
# saves ~30-90s per run on a typical day, more on fresh-DB runs where
# the 200-symbol fundamentals batch hits multiple stale tickers.
# ────────────────────────────────────────────────────────────────────────────
_YF_404_TTL_DAYS = 30   # Re-try after 30 days in case Yahoo catches up

def _silence_yfinance_logger():
    """Suppress yfinance's noisy 'HTTP Error 404: ...' prints. Idempotent."""
    try:
        import logging
        for name in ("yfinance", "yfinance.scrapers.quote", "yfinance.data"):
            logging.getLogger(name).setLevel(logging.CRITICAL)
    except Exception:
        pass

def _load_yf_404_cache(conn) -> set:
    """Return set of (symbol, suffix) tuples that 404'd within TTL."""
    try:
        cutoff = (datetime.datetime.now(IST) - timedelta(days=_YF_404_TTL_DAYS)).strftime("%Y-%m-%d")
        rows = conn.execute(
            "SELECT symbol, suffix FROM failed_yfinance_lookups WHERE failed_on >= ?",
            (cutoff,)
        ).fetchall()
        return {(r[0], r[1]) for r in rows}
    except Exception:
        return set()

def _record_yf_404(conn, symbol: str, suffix: str):
    """Record a 404 lookup so we skip it on subsequent runs (within TTL)."""
    try:
        today = datetime.datetime.now(IST).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT OR REPLACE INTO failed_yfinance_lookups (symbol, suffix, failed_on, error_type) "
            "VALUES (?, ?, ?, ?)",
            (symbol, suffix, today, "404")
        )
        conn.commit()
    except Exception:
        pass


# v17.27: how many stocks are fetched is decided in ONE place, max_symbols of
# fetch_nse_fundamentals. The passes below take every stock they are given: a limit of
# their own (100 / 150 before) left 60 of 210 stocks without quarter and growth.


def _fetch_yfinance_data(symbols: list, conn=None) -> dict:
    """
    Fetch PE, EPS, PB, Beta, MCap, Sector via yfinance (Yahoo Finance).
    Works on GitHub Actions — Yahoo Finance has no bot detection for data APIs.
    Returns {symbol: {pe, eps, pb, beta, mcap_cr, sector, company_name, div_yield}}
    """
    try:
        import yfinance as yf
    except ImportError:
        return {}

    # v12.8 (#14): silence yfinance's noisy logger so 'HTTP Error 404' lines
    # don't pollute production run logs.
    _silence_yfinance_logger()

    # v12.8 (#14): pre-load 404 cache. Skip symbols that 404'd within TTL.
    _yf_skip = _load_yf_404_cache(conn) if conn is not None else set()
    _yf_404_skipped = 0
    _yf_404_new = 0

    # NOTE: yfinance 1.3.0 does NOT accept a session= parameter in Ticker().
    # Passing session= raises TypeError → all symbols silently fail.
    # Plain yf.Ticker(sym) works reliably — confirmed by test_yfinance.py (165 keys).

    result = {}
    # Per-symbol loop — yf.Tickers() batch is unreliable in yfinance 1.x.
    for sym in symbols:
        # v12.8 (#14): skip if recently 404'd
        if (sym, ".NS") in _yf_skip:
            _yf_404_skipped += 1
            continue
        try:
            info = yf.Ticker(sym + ".NS").info
            # yfinance >=0.2 uses "currentPrice"; older used "regularMarketPrice"
            if not info:
                # Empty info → likely a 404. Cache it.
                if conn is not None:
                    _record_yf_404(conn, sym, ".NS")
                    _yf_404_new += 1
                continue
            _price = (info.get("currentPrice") or
                      info.get("regularMarketPrice") or
                      info.get("previousClose") or 0)
            if not _price:
                # Truly no data → likely a 404 surfaced as empty. Cache.
                if conn is not None:
                    _record_yf_404(conn, sym, ".NS")
                    _yf_404_new += 1
                continue
            mcap_inr = float(info.get("marketCap", 0) or 0)
            def _yf(k, m=1.0, d=0.0):
                try: return round(float(info.get(k) or 0) * m, 4)
                except: return d
            # v10.16 FIX #4 (revised Option B): valuation ratios use threshold
            # sentinels — DB still stores clean numbers (max ±VALUATION_CAP) for
            # hygiene, but master_funnel display-layer converts any value at/above
            # the threshold to '—' so the Excel honestly signals "P/E not meaningful"
            # rather than showing 1000 which users could misread as "1000× earnings".
            # Thresholds match the display-layer logic in master_funnel.py:
            #   PE, PB, PS, EV/EBITDA > 500 → display "—" (was cap 1000, v10.15)
            #   PEG > 50                    → display "—" (was cap 100, v10.15)
            # Real quality businesses never exceed these bounds, so threshold still
            # preserves every plausible premium; over-threshold = EPS or EBITDA near
            # zero (arithmetic noise), shown honestly as "—".
            def _yf_ratio(k, cap=500):
                try: v = float(info.get(k) or 0)
                except: return 0.0
                if v > cap:   return float(cap)      # persisted at cap; display → "—"
                if v < -cap:  return float(-cap)
                return round(v, 4)
            result[sym] = {
                "pe":            _yf_ratio("trailingPE"),
                "eps":           _yf("trailingEps"),
                "pb":            _yf_ratio("priceToBook"),
                "beta":          _yf("beta", d=1.0) or 1.0,
                "mcap_cr":       round(mcap_inr / 1e7, 2),
                "price":         round(float(_price), 4),     # v17.26.2: what the ratios are based on
                "sector":        str(info.get("sector") or ""),
                "company_name":  str(info.get("longName") or ""),
                # Stored in PERCENT, from Rs per share / price (v17.26: of Yahoo's two
                # yearly dividends the one that fits profit x payout).
                "div_yield":     _dividend_yield(_price, _yf("trailingAnnualDividendRate"), _yf("dividendRate"),
                                                 _yf("payoutRatio"), _yf("trailingEps"), _yf("dividendYield")),
                "roe":           _yf("returnOnEquity", m=100),
                "roa":           _yf("returnOnAssets", m=100),
                "debt_equity":   _yf("debtToEquity"),     # percent of equity (45.2 = 0.452)
                "current_ratio": _yf("currentRatio"),
                "quick_ratio":   _yf("quickRatio"),
                # Compute CR from balance sheet — try multiple yfinance field names
                "_cr_computed": (lambda ca, cl: round(ca/cl, 3) if ca > 0 and cl > 0 else 0)(
                    float(info.get("totalCurrentAssets") or
                          info.get("currentAssets") or 0),
                    float(info.get("totalCurrentLiabilities") or
                          info.get("currentLiabilities") or 1)
                ),
                "gross_margin":  _yf("grossMargins", m=100),
                "ebitda_margin": _yf("ebitdaMargins", m=100),
                "net_margin":    _yf("profitMargins", m=100),
                # Latest quarter against the same quarter a year before. v17.26: the
                # third pass replaces both with the growth worked out from the
                # quarterly statement when that has both quarters (Coal India: Yahoo
                # 64 %, statement and published result 21 %).
                # v10.14: cap at ±500% — on tiny-revenue micro-caps it can
                # return 100+ (10,000%+). Clamping preserves real growth
                # stories while filtering junk signals.
                "rev_yoy":       max(-500, min(500, _yf("revenueGrowth", m=100) or 0)),
                "pat_yoy":       max(-500, min(500, _yf("earningsGrowth", m=100) or 0)),
                "total_cash":    round(float(info.get("totalCash") or 0)/1e7, 2),
                "total_debt":    round(float(info.get("totalDebt") or 0)/1e7, 2),
                "ebitda_ttm":    round(float(info.get("ebitda") or 0)/1e7, 2),        # last 12 months
                "revenue_ttm":   round(float(info.get("totalRevenue") or 0)/1e7, 2),  # last 12 months
                "fcf":           round(float(info.get("freeCashflow") or 0)/1e7, 2),
                "operating_cf":  round(float(info.get("operatingCashflow") or 0)/1e7, 2),
                "total_current_assets": round(float(info.get("totalCurrentAssets") or 0)/1e7, 2),
                "total_current_liab":   round(float(info.get("totalCurrentLiabilities") or 0)/1e7, 2),
                "payout_ratio":  _yf("payoutRatio", m=100),
                "ps":            _yf_ratio("priceToSalesTrailing12Months"),
                "ev_ebitda":     _yf_ratio("enterpriseToEbitda"),
                "peg":           _yf_ratio("pegRatio", cap=50),   # v10.16: was 100; display → "—" above 50
                "promoter_pct":  _yf("heldPercentInsiders", m=100),
                "inst_pct":      _yf("heldPercentInstitutions", m=100),
            }
        except Exception as _yfe:
            # v12.8 (#14): cache 404s so we skip them next run.
            # Detect 404 by error string (yfinance wraps urllib HTTPError).
            _es = str(_yfe).lower()
            if conn is not None and ("404" in _es or "not found" in _es):
                _record_yf_404(conn, sym, ".NS")
                _yf_404_new += 1
        time.sleep(0.5)  # polite delay per symbol

    # v12.8 (#14): summary line so user sees the cache effect
    if _yf_404_skipped or _yf_404_new:
        print(f"      yfinance 404 cache: {_yf_404_skipped} skipped (recently failed), "
              f"{_yf_404_new} newly recorded")

    # Second pass: balance_sheet fetch for stocks still missing CR
    # Fixes: correct row names (no 'Total' prefix), .NS + .BO, quarterly fallback,
    #        proper QR = (CA - Inventory) / CL
    missing_cr = [s for s, d in result.items()
                  if d.get("current_ratio", 0) == 0 and d.get("_cr_computed", 0) == 0]
    if missing_cr:
        import yfinance as _yf2

        def _get_bs_row(bs_index, keywords, excludes=()):
            """Find row matching ALL keywords, excluding any in excludes."""
            for r in bs_index:
                rs = str(r).lower()
                if all(k.lower() in rs for k in keywords) and                    not any(e.lower() in rs for e in excludes):
                    return r
            return None

        def _bs_val(bs, row):
            try:
                return float(bs.loc[row].iloc[0] or 0)
            except Exception:
                return 0.0

        for sym in missing_cr:
            _cr_val = 0.0
            _qr_val = 0.0
            for suffix in (".NS", ".BO"):
                # v12.8 (#14): skip if this (symbol, suffix) recently 404'd
                if (sym, suffix) in _yf_skip:
                    continue
                try:
                    _tk = _yf2.Ticker(sym + suffix)
                    for _bs in [_tk.balance_sheet, _tk.quarterly_balance_sheet]:
                        if _bs is None or _bs.empty:
                            continue
                        _ca_row = _get_bs_row(_bs.index, ["current", "assets"],
                                              excludes=["non current", "noncurrent", "other"])
                        _cl_row = _get_bs_row(_bs.index, ["current", "liabilit"],
                                              excludes=["non current", "noncurrent",
                                                        "deferred", "other"])
                        if _ca_row and _cl_row:
                            _ca = _bs_val(_bs, _ca_row)
                            _cl = _bs_val(_bs, _cl_row)
                            if _ca > 0 and _cl > 0:
                                _cr_val = round(_ca / _cl, 3)
                                _inv_row = _get_bs_row(_bs.index, ["inventor"],
                                                       excludes=["non", "other"])
                                _inv = _bs_val(_bs, _inv_row) if _inv_row else 0.0
                                _qr_val = round((_ca - _inv) / _cl, 3) if _cl > 0                                           else round(_cr_val * 0.8, 3)
                                break
                    if _cr_val > 0:
                        break
                    time.sleep(0.2)
                except Exception as _bse:
                    # v12.8 (#14): cache 404s from CR-fallback path too
                    _es = str(_bse).lower()
                    if conn is not None and ("404" in _es or "not found" in _es):
                        _record_yf_404(conn, sym, suffix)

            if _cr_val > 0:
                result[sym]["current_ratio"] = _cr_val
                result[sym]["quick_ratio"]   = max(_qr_val, 0.1)

    # ── Third pass: quarterly + annual income statement for growth/margin fields ──
    # Populates: npm_q1/q2/q3, margin_expansion, q_rev/pat/ebitda (₹Cr, latest
    #            quarter) + q_end (its last day), rev_yoy / pat_yoy,
    #            rev_cagr_1y/3y, pat_cagr_1y/3y, ebitda_cagr_1y
    # Runs on the FULL symbols list (not just those that got basic info in pass 1)
    # because quarterly_income_stmt uses a different Yahoo endpoint from .info —
    # it works independently even when the batch .info call fails.
    if symbols:
        import yfinance as _yf3

        def _is_val(df, row_keywords, col_idx):
            """Extract a numeric value from an income-stmt DataFrame safely.
            Tries multiple row-name variants (yfinance names differ across versions).
            row_keywords = list of keyword sets to try in order, e.g.
              [["Total Revenue"], ["Revenue"], ["TotalRevenue"]]
            """
            if df is None or df.empty:
                return 0.0
            idx_lower = {str(r).lower(): r for r in df.index}
            for kws in row_keywords:
                for idx_str, real_row in idx_lower.items():
                    if all(k.lower() in idx_str for k in kws):
                        try:
                            cols = list(df.columns)
                            if col_idx >= len(cols):
                                return 0.0
                            v = df.loc[real_row, cols[col_idx]]
                            return float(v) if v is not None and str(v) != "nan" else 0.0
                        except Exception:
                            return 0.0
            return 0.0

        def _ebitda_val(df, col_idx):
            """Get EBITDA value, preferring plain 'EBITDA' row over 'Normalized EBITDA'.
            yfinance 1.3.0 returns both; plain EBITDA is more accurate."""
            if df is None or df.empty:
                return 0.0
            idx_lower = {str(r).lower(): r for r in df.index}
            # Pass 1: exact "ebitda" row excluding any "normalized" qualifier
            for idx_str, real_row in idx_lower.items():
                if idx_str.strip() == "ebitda" or \
                   ("ebitda" in idx_str and "normalized" not in idx_str
                    and "adjusted" not in idx_str):
                    try:
                        cols = list(df.columns)
                        if col_idx >= len(cols): return 0.0
                        v = df.loc[real_row, cols[col_idx]]
                        return float(v) if v is not None and str(v) != "nan" else 0.0
                    except Exception:
                        return 0.0
            # Pass 2: any EBITDA including normalized
            for idx_str, real_row in idx_lower.items():
                if "ebitda" in idx_str:
                    try:
                        cols = list(df.columns)
                        if col_idx >= len(cols): return 0.0
                        v = df.loc[real_row, cols[col_idx]]
                        return float(v) if v is not None and str(v) != "nan" else 0.0
                    except Exception:
                        return 0.0
            # Pass 3: operating income as last resort
            return _is_val(df, [["operating income"]], col_idx)

        def _safe_cagr(v_new, v_old, years):
            """
            CAGR % rounded to 2dp. Returns 0 if inputs invalid or NaN.

            v10.14: Cap at ±500% to prevent tiny-base distortions.
            Background: yfinance occasionally reports Q3 revenues of ₹0.13 Cr or
            prior-year EBITDA near ₹1 Cr. When CAGR uses these as v_old, the
            formula (v_new/v_old)^(1/n) − 1 yields 10,000%+ "growth" figures
            that tell the user nothing real. Real India-listed businesses
            rarely sustain >500% CAGR on any metric, so clamping there
            preserves meaningful signals while filtering the math artefacts.
            Values beyond ±500% are still flagged (extreme growth/decline)
            without drowning the downstream display.
            """
            try:
                import math as _math
                if v_old <= 0 or v_new <= 0 or years <= 0:
                    return 0.0
                if _math.isnan(v_new) or _math.isnan(v_old):
                    return 0.0
                result = round(((v_new / v_old) ** (1.0 / years) - 1.0) * 100, 2)
                if _math.isnan(result):
                    return 0.0
                # v10.14: clamp tiny-base distortions at ±500%
                if result > 500.0:   return 500.0
                if result < -500.0:  return -500.0
                return result
            except Exception:
                return 0.0

        # Row-name keyword lists for each metric (try in order — first match wins)
        _REV  = [["total revenue"], ["operating revenue"], ["totalrevenue"], ["revenue"]]
        _PAT  = [["net income common"], ["net income"], ["netincome"],
                 ["net profit"], ["profit after tax"]]
        # For EBITDA: prefer plain "EBITDA" row over "Normalized EBITDA"
        # _is_val will try each keyword set in order; within a set it takes first match.
        # We separate "ebitda" (no qualifier) from "normalized ebitda" by checking
        # that "normalized" is NOT in the row name for the first attempt.

        for _sym in symbols:
            # v12.8 (#14): skip if recently 404'd
            if (_sym, ".NS") in _yf_skip:
                continue
            try:
                _tk3 = _yf3.Ticker(_sym + ".NS")

                # ── Quarterly income statement ─────────────────────────────
                # Columns ordered newest → oldest: col[0]=most recent Q, col[1]=Q-1, etc.
                _qi = None
                for _attr in ("quarterly_income_stmt", "quarterly_financials"):
                    _qi = getattr(_tk3, _attr, None)
                    if _qi is not None and not _qi.empty:
                        break

                if _qi is not None and not _qi.empty and len(_qi.columns) >= 3:
                    # Q1 = most recent quarter (col 0), Q2 = col 1, Q3 = col 2
                    _rev_q0 = _is_val(_qi, _REV,  0)
                    _rev_q1 = _is_val(_qi, _REV,  1)
                    _rev_q2 = _is_val(_qi, _REV,  2)
                    _pat_q0 = _is_val(_qi, _PAT,  0)
                    _pat_q1 = _is_val(_qi, _PAT,  1)
                    _pat_q2 = _is_val(_qi, _PAT,  2)

                    # NPM = Net Profit Margin = PAT / Revenue * 100
                    # v10.15 FIX #2: clamp at ±500% to prevent tiny-revenue
                    # denominator distortions (EMAMIREAL: Q3 PAT on tiny Q3
                    # rev → -845% NPM, which is math-noise, not signal).
                    # Same design as v10.14 _safe_cagr clamp.
                    def _npm_clamp(pat, rev):
                        if not (rev > 0): return 0.0
                        v = round(pat / rev * 100, 2)
                        if v > 500.0:   return 500.0
                        if v < -500.0:  return -500.0
                        return v
                    _npm_q1 = _npm_clamp(_pat_q0, _rev_q0)
                    _npm_q2 = _npm_clamp(_pat_q1, _rev_q1)
                    _npm_q3 = _npm_clamp(_pat_q2, _rev_q2)

                    # Margin Expansion = "YES" when NPM has risen 3 consecutive quarters
                    # i.e. Q3(oldest) < Q2 < Q1(newest)  — improving trend
                    _mexp = "YES" if (_npm_q1 > 0 and _npm_q2 > 0 and _npm_q3 > 0
                                      and _npm_q3 < _npm_q2 < _npm_q1) else "NO"

                    # Ensure entry exists even if pass-1 batch .info returned nothing
                    if _sym not in result:
                        result[_sym] = {}
                    if _npm_q1 != 0: result[_sym]["npm_q1"] = _npm_q1
                    if _npm_q2 != 0: result[_sym]["npm_q2"] = _npm_q2
                    if _npm_q3 != 0: result[_sym]["npm_q3"] = _npm_q3
                    result[_sym]["margin_expansion"] = _mexp

                if _qi is not None and not _qi.empty:
                    # v17.26: the LATEST quarter. Until then this read column 2, the
                    # quarter two before it, under a heading that said "latest".
                    result.setdefault(_sym, {}).update(_latest_quarter(
                        _qi, lambda c: _is_val(_qi, _REV, c),
                        lambda c: _is_val(_qi, _PAT, c),
                        lambda c: _ebitda_val(_qi, c)))

                # ── Annual income statement for CAGR ──────────────────────
                # Columns ordered newest → oldest: col[0]=FY current, col[1]=FY-1, col[3]=FY-3
                _ai = None
                for _attr in ("income_stmt", "financials"):
                    _ai = getattr(_tk3, _attr, None)
                    if _ai is not None and not _ai.empty:
                        break

                if _ai is not None and not _ai.empty and len(_ai.columns) >= 2:
                    _rev_y0 = _is_val(_ai, _REV,  0)   # latest FY
                    _rev_y1 = _is_val(_ai, _REV,  1)   # FY-1
                    _pat_y0 = _is_val(_ai, _PAT,  0)
                    _pat_y1 = _is_val(_ai, _PAT,  1)
                    _ebi_y0 = _ebitda_val(_ai, 0)
                    _ebi_y1 = _ebitda_val(_ai, 1)

                    # 1Y CAGR (= simple YoY when n=1)
                    _rc1 = _safe_cagr(_rev_y0, _rev_y1, 1)
                    _pc1 = _safe_cagr(_pat_y0, _pat_y1, 1)
                    _ec1 = _safe_cagr(_ebi_y0, _ebi_y1, 1)

                    # Ensure entry exists even if pass-1 batch .info returned nothing
                    if _sym not in result:
                        result[_sym] = {}
                    if _rc1 != 0: result[_sym]["rev_cagr_1y"]   = _rc1
                    if _pc1 != 0: result[_sym]["pat_cagr_1y"]   = _pc1
                    if _ec1 != 0: result[_sym]["ebitda_cagr_1y"] = _ec1

                    # 3Y CAGR requires at least 4 annual columns
                    if len(_ai.columns) >= 4:
                        _rev_y3 = _is_val(_ai, _REV, 3)
                        _pat_y3 = _is_val(_ai, _PAT, 3)
                        _rc3 = _safe_cagr(_rev_y0, _rev_y3, 3)
                        _pc3 = _safe_cagr(_pat_y0, _pat_y3, 3)
                        if _rc3 != 0: result[_sym]["rev_cagr_3y"] = _rc3
                        if _pc3 != 0: result[_sym]["pat_cagr_3y"] = _pc3

                time.sleep(0.3)   # polite rate-limit delay per symbol
            except Exception as _ie:
                # v12.8 (#14): cache 404s
                _es = str(_ie).lower()
                if conn is not None and ("404" in _es or "not found" in _es):
                    _record_yf_404(conn, _sym, ".NS")
                # never break the outer loop — missing data is fine

    return result


def fetch_nse_fundamentals(conn, symbols: list, max_symbols: int = 500):
    """
    Populate fundamental data for symbols using multiple free sources.
    Source priority (all work on GitHub Actions without bot detection):
      1. EQUITY_L.csv         → company names (NSE static file)
      2. NSE index CSVs       → sector/industry (NSE static files)
      3. yfinance             → PE, EPS, PB, Beta, MCap, Div Yield (Yahoo Finance)
      4. NSE JSON API         → fallback (blocked on GH Actions, kept for local runs)
    Skips symbols with pe_ttm>0 AND company_name already populated (within 7 days).
    """
    today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
    cutoff    = (datetime.datetime.now(IST) - timedelta(days=7)).strftime("%Y-%m-%d")

    # Skip symbols already fully populated within 7 days
    already_fm = {r[0] for r in conn.execute(
        """SELECT symbol FROM fundamental_metrics
           WHERE date >= ? AND pe_ttm > 0
           AND (div_yield IS NOT NULL AND div_yield > 0 AND div_yield <= 25)
           AND (current_ratio IS NOT NULL AND current_ratio > 0)
           AND q_end > ''""",      # '' = no quarter found: ask again
        (cutoff,)
    ).fetchall()}
    already_cn = {r[0] for r in conn.execute(
        "SELECT symbol FROM symbol_master WHERE company_name != '' AND company_name IS NOT NULL"
    ).fetchall()}
    already = already_fm & already_cn
    to_fetch = [s for s in symbols if s not in already][:max_symbols]

    if not to_fetch:
        print(f"   Fundamentals: all {len(symbols)} symbols up to date. Skipping.")
        return

    print(f"   Fetching fundamentals for {len(to_fetch)} symbols via NSE API...")

    # ── SOURCE 1: EQUITY_L.csv → company names ────────────────────────────────
    equity_master = _fetch_equity_master()
    if equity_master:
        print(f"   ✅ EQUITY_L.csv: {len(equity_master)} company names loaded")
        for sym in to_fetch:
            cname = equity_master.get(sym, "")
            if cname:
                conn.execute(
                    "UPDATE symbol_master SET company_name=? WHERE symbol=? "
                    "AND (company_name='' OR company_name IS NULL)",
                    (cname, sym)
                )
        conn.commit()
    else:
        print("   ⚠️  EQUITY_L.csv unavailable")

    # ── SOURCE 2: NSE index CSVs → sector/industry ───────────────────────────
    sector_map = _fetch_nse_index_sectors()
    if sector_map:
        print(f"   ✅ NSE index CSVs: {len(sector_map)} sectors loaded")
        for sym in to_fetch:
            sec = sector_map.get(sym, "")
            if sec:
                conn.execute(
                    "UPDATE symbol_master SET sector=? WHERE symbol=? "
                    "AND (sector='' OR sector IS NULL OR sector='General')",
                    (sec, sym)
                )
        conn.commit()
    else:
        print("   ⚠️  NSE index CSVs unavailable")

    # ── SOURCE 3: yfinance → PE, EPS, PB, Beta, MCap ─────────────────────────
    yf_data = _fetch_yfinance_data(to_fetch, conn=conn)   # v12.8 (#14): pass conn for 404 cache
    print(f"   ✅ yfinance: {len(yf_data)}/{len(to_fetch)} symbols fetched")

    today_str2 = datetime.datetime.now(IST).strftime("%Y-%m-%d")
    fm_rows = []
    sh_rows = []
    ok = len(yf_data)
    fail = len(to_fetch) - ok

    for sym, d in yf_data.items():
        # Update symbol_master with yfinance data (overrides EQUITY_L where available)
        cn = d.get("company_name","")
        sec = d.get("sector","")
        eps = d.get("eps", 0)
        pe  = d.get("pe",  0)
        mcap = d.get("mcap_cr", 0)
        if cn:
            conn.execute("UPDATE symbol_master SET company_name=? WHERE symbol=?", (cn, sym))
        if sec:
            conn.execute("UPDATE symbol_master SET sector=? WHERE symbol=?", (sec, sym))
        conn.execute(
            "UPDATE symbol_master SET updated_on=? WHERE symbol=?",
            (today_str2 + f"|eps={eps}|mcap={mcap}|pe={pe}|px={d.get('price', 0)}", sym)
        )

        # v12.7 (#9 FIX): filter exchange='NSE'. Pre-fix, for dual-listed
        # symbols this returned whichever exchange's row was inserted
        # last (BSE close ≈ NSE close, but typically off by 0.1–0.5%).
        # Earnings yield computation got a marginally wrong CMP. Pinning
        # to NSE eliminates the silent drift.
        cmp = float((conn.execute(
            "SELECT close FROM daily_prices WHERE symbol=? "
            "AND exchange='NSE' ORDER BY date DESC LIMIT 1", (sym,)
        ).fetchone() or (0,))[0])

        pb  = d.get("pb", 0)
        ey  = round((eps / cmp * 100), 2) if cmp > 0 and eps > 0 else 0
        roe = round(eps * pe / (pb * cmp), 2) if pb > 0 and cmp > 0 and pe > 0 else 0

        fm_rows.append({
            "symbol":       sym,   "date":         today_str2,
            "pe_ttm":       pe,    "pb":            pb,
            "earn_yield":   ey,
            "roe":          d.get("roe", 0),
            "roa":          d.get("roa", 0),
            "gross_margin": d.get("gross_margin", 0),
            "ebitda_margin":d.get("ebitda_margin", 0),
            "net_margin":   d.get("net_margin", 0),
            "de_ratio":     d.get("debt_equity", 0),    # DB col = de_ratio
            # Use direct currentRatio if available, else compute from assets/liabilities
            "current_ratio":d.get("current_ratio", 0) or d.get("_cr_computed", 0),
            "quick_ratio":  d.get("quick_ratio", 0),
            "total_debt_cr":d.get("total_debt", 0),
            "cash_cr":      d.get("total_cash", 0),
            "fcf_cr":       d.get("fcf", 0),
            "fcf_yield":    round(d.get("fcf",0)/d.get("mcap_cr",1)*100,4) if d.get("mcap_cr",0)>0 else 0,
            "ps":           d.get("ps", 0),
            "ev_ebitda":    d.get("ev_ebitda", 0),
            "peg":          d.get("peg", 0),
            # Extra balance sheet fields for P/CF and derived ratios
            "operating_cf_cr":    d.get("operating_cf", 0),
            "curr_assets_cr":     d.get("total_current_assets", 0),
            "curr_liab_cr":       d.get("total_current_liab", 0),
            # ── FIX: keys fetched by yfinance but were missing from INSERT ──
            "div_yield":    d.get("div_yield", 0),      # dividendYield ×100
            "payout_ratio": d.get("payout_ratio", 0),   # payoutRatio ×100
            "rev_yoy":      d.get("rev_yoy", 0),        # revenueGrowth ×100
            "pat_yoy":      d.get("pat_yoy", 0),        # earningsGrowth ×100
            # ── Quarterly NPM / Margin Expansion (from third pass) ─────────
            "npm_q1":           d.get("npm_q1", 0),
            "npm_q2":           d.get("npm_q2", 0),
            "npm_q3":           d.get("npm_q3", 0),
            "margin_expansion": 1 if d.get("margin_expansion") == "YES" else 0,
            # ── Latest quarter in ₹ Crore, and the last 12 months ──────────
            "q_rev_cr":         d.get("q_rev",     0),
            "q_pat_cr":         d.get("q_pat",     0),
            "q_ebitda_cr":      d.get("q_ebitda",  0),
            "q_end":            d.get("q_end",    ""),
            "ebitda_ttm_cr":    d.get("ebitda_ttm",  0),
            "revenue_ttm_cr":   d.get("revenue_ttm", 0),
            # ── Growth CAGRs (from third pass) ─────────────────────────────
            "rev_cagr_1y":      d.get("rev_cagr_1y",    0),
            "rev_cagr_3y":      d.get("rev_cagr_3y",    0),
            "pat_cagr_1y":      d.get("pat_cagr_1y",    0),
            "pat_cagr_3y":      d.get("pat_cagr_3y",    0),
            "ebitda_cagr_1y":   d.get("ebitda_cagr_1y", 0),
        })

        # ── FIX: populate shareholding table from yfinance holding data ──────
        # sh_rows was declared but never populated — promoter% and FII% always blank
        _promo = d.get("promoter_pct", 0)
        _inst  = d.get("inst_pct", 0)    # heldPercentInstitutions = FII+DII combined
        if _promo > 0 or _inst > 0:
            sh_rows.append({
                "symbol":      sym,
                "date":        today_str2,
                "promoter_pct":round(_promo, 2),
                "promoter_qoq":0.0,          # QoQ change not available from yfinance
                "pledge_pct":  0.0,           # BSE filings only — not in yfinance
                "pledge_dir":  "",
                "fii_pct":     round(_inst, 2),  # inst_pct = FII+DII combined (best proxy)
                "fii_qoq":     0.0,
                "dii_pct":     0.0,              # Cannot separate DII from yfinance
                "dii_qoq":     0.0,
                "public_float":round(max(0, 100 - _promo - _inst), 2),
            })

    conn.commit()

    # ── SOURCE 4: NSE JSON API fallback (works locally, often blocked on GH Actions) ─
    nse_ok = 0
    if len(yf_data) < len(to_fetch) * 0.5:
        # yfinance got less than 50% → try NSE JSON API
        still_needed = [s for s in to_fetch if s not in yf_data][:50]
        session, session_type = _make_nse_session()
        print(f"   Trying NSE API ({session_type}) for {len(still_needed)} remaining symbols...")
        time.sleep(2)
        for sym in still_needed:
            try:
                quote = _nse_quote(sym, session)
                if quote and quote.get("pe", 0) > 0:
                    nse_ok += 1
                    # merge into fm_rows (same logic as yf_data above)
                    eps = quote.get("eps", 0); pe = quote.get("pe", 0)
                    pb  = quote.get("pb", 0)
                    # v12.7 (#9 FIX): filter exchange='NSE' — same pattern
                    # as the yfinance branch above.
                    cmp = float((conn.execute(
                        "SELECT close FROM daily_prices WHERE symbol=? "
                        "AND exchange='NSE' ORDER BY date DESC LIMIT 1", (sym,)
                    ).fetchone() or (0,))[0])
                    ey  = round((eps / cmp * 100), 2) if cmp > 0 and eps > 0 else 0
                    fm_rows.append({
                        "symbol": sym, "date": today_str2,
                        "pe_ttm": pe, "pb": pb, "earn_yield": ey,
                        "div_yield": 0, "roe": 0, "rev_yoy": 0, "pat_yoy": 0,
                    })
                    if quote.get("company_name"):
                        conn.execute(
                            "UPDATE symbol_master SET company_name=? WHERE symbol=?",
                            (quote["company_name"], sym)
                        )
            except Exception:
                pass
            time.sleep(0.3)
        print(f"   NSE API: {nse_ok} additional symbols fetched")

    # ── v10.6 FIX (Bug #3): NSE shareholding enrichment for DII separation ────
    # yfinance only provides heldPercentInstitutions (FII+DII combined).
    # NSE corp-info API returned separate fiisTotal and diisTotal — retired
    # (404) since v17.13.3; the live endpoint gives promoter vs public only, so
    # DII stays 0 (shown "—"). This loop still refreshes promoter % and QoQ.
    # We call this for symbols where dii_pct is still 0 after yfinance pass.
    # Only attempts top-100 to respect NSE rate limits.
    #
    # v13.0: also captures Pro QoQ Δ / FII QoQ Δ / DII QoQ Δ from the same
    # API response (NSE returns 2-4 quarters in shareholdingPatterns.data,
    # so reading prior-quarter values is a free upgrade — zero new calls).
    if sh_rows:
        try:
            _nse_session_obj, _ = _make_nse_session()
            _nse_dii_count = 0
            _nse_qoq_count = 0
            _nse_attempts = 0
            for _row in sh_rows[:100]:   # rate-limit guard: top 100 only
                _need_dii = _row.get("dii_pct", 0) <= 0
                _need_qoq = (_row.get("promoter_qoq", 0) == 0 and
                             _row.get("fii_qoq", 0) == 0 and
                             _row.get("dii_qoq", 0) == 0)
                # Skip only if both DII and QoQ are already populated
                if not _need_dii and not _need_qoq:
                    continue
                _nse_attempts += 1
                try:
                    _nse_sh = _nse_shareholding(_row["symbol"], _nse_session_obj)
                    if not _nse_sh:
                        continue

                    if _nse_sh.get("dii_pct", 0) > 0 and _need_dii:
                        _row["dii_pct"]      = round(_nse_sh["dii_pct"], 2)
                        # If NSE also gave us better FII (separated), prefer it
                        if _nse_sh.get("fii_pct", 0) > 0:
                            _row["fii_pct"]  = round(_nse_sh["fii_pct"], 2)
                        # Recompute public_float with the corrected breakdown
                        _p = _row.get("promoter_pct", 0)
                        _f = _row.get("fii_pct", 0)
                        _d = _row.get("dii_pct", 0)
                        _row["public_float"] = round(max(0, 100 - _p - _f - _d), 2)
                        _nse_dii_count += 1

                    # v13.0: capture QoQ deltas (only when prior quarter present)
                    _wrote_qoq = False
                    if "promoter_qoq" in _nse_sh:
                        _row["promoter_qoq"] = round(_nse_sh["promoter_qoq"], 2)
                        _wrote_qoq = True
                    if "fii_qoq" in _nse_sh:
                        _row["fii_qoq"]      = round(_nse_sh["fii_qoq"], 2)
                        _wrote_qoq = True
                    if "dii_qoq" in _nse_sh:
                        _row["dii_qoq"]      = round(_nse_sh["dii_qoq"], 2)
                        _wrote_qoq = True
                    if _wrote_qoq:
                        _nse_qoq_count += 1
                except Exception:
                    pass
                time.sleep(0.3)   # respect NSE rate limit
            # v17.16: NSE's live shareholding API exposes promoter vs public only,
            # so DII is always 0 here — say so instead of reporting "0/N" as if
            # the enrichment had failed.
            print(f"   NSE shareholding: promoter QoQ for {_nse_qoq_count}/{_nse_attempts} symbols"
                  + (f", DII for {_nse_dii_count}" if _nse_dii_count else
                     " (DII not exposed by NSE's free API — shown as —)"))
        except Exception as _e:
            print(f"   ⚠️  NSE shareholding enrichment skipped: {_e}")

    # ── v13.0: NSE BULK PLEDGE DATA — single API call for all stocks ──────────
    # NSE publishes a daily aggregated pledge report at:
    #   https://www.nseindia.com/api/corporates-pledgedata?index=equities
    # ONE call returns the latest pledge filing for every listed company, so
    # this is dramatically cheaper than per-symbol calls. Pre-v13.0 the
    # `pledge_pct` column was hardcoded to 0 from yfinance (free tier doesn't
    # provide pledge data); now it gets real values that feed the spike
    # anti-trigger guard (pledge > 20% suppresses Spike Score).
    if sh_rows:
        try:
            from ingestion.nse_pledge import (fetch_bulk_pledge_data,
                                              merge_pledge_into_rows)
            _pledge_session, _ = _make_nse_session()
            _pledge_map = fetch_bulk_pledge_data(_pledge_session)

            # Exchange data only. A hand-maintained CSV was tried here and
            # removed: pledge % feeds the spike anti-trigger guard, and a
            # figure kept up to date by remembering to update it is one that
            # eventually is not - at which point it still LOOKS like data and
            # the guard acts on a number nobody has checked in months. An
            # honest "—" is worse to read and better to trust.
            # v17.13.7: SNAPSHOT FALLBACK for the HISTORY write. On GitHub Actions the
            # live bulk-pledge call returns an empty body, so _pledge_map is {} and
            # every daily shareholding row was persisted with pledge_pct = 0. The
            # quarterly pledge_dir compares today vs a >=90-day-old row from THIS
            # table, so 0-vs-0 would have kept Pledge Direction at "—" forever, even
            # after the snapshot fixed the display. Now: if the live map is empty,
            # use the validated snapshot (exchange data, dated, freshness-gated <=14d
            # in ingestion.nse_snapshot) so real values accumulate as history.
            # This is NOT the rejected hand-maintained CSV: the snapshot carries a
            # fetched_at and is refused when stale, which is the property that
            # comment says a source must have. Live data still wins when present.
            _pledge_src = "live NSE"
            if not _pledge_map:
                try:
                    from ingestion.nse_snapshot import load_snapshot as _load_snap
                    _snap_p = (_load_snap(quiet=True) or {}).get("pledge") or {}
                    if _snap_p:
                        _pledge_map = {k: float(v) for k, v in _snap_p.items()}
                        _pledge_src = "snapshot (live returned nothing)"
                except Exception as _snpe:
                    print(f"   ℹ️  pledge snapshot fallback unavailable: {_snpe}")
            if _pledge_map:
                _pledge_updated = merge_pledge_into_rows(sh_rows, _pledge_map)
                print(f"   NSE bulk pledge [{_pledge_src}]: {len(_pledge_map):,} symbols in source, "
                      f"{_pledge_updated} matched in funnel -> persisted to shareholding history")
            # else: fetch_bulk_pledge_data already logged a single ℹ️ line (v15.2.1)
        except Exception as _ple:
            print(f"   ⚠️  NSE bulk pledge fetch skipped: {_ple}")

    if fm_rows:
        upsert(pd.DataFrame(fm_rows), "fundamental_metrics", conn)
    if sh_rows:
        upsert(pd.DataFrame(sh_rows), "shareholding", conn)

    print(f"   Fundamentals: {ok + nse_ok} fetched, {fail - nse_ok} failed → "
          f"fundamental_metrics: {len(fm_rows)} rows, shareholding: {len(sh_rows)} rows")

def fetch_deep_fundamentals(symbol):
    ticker = yf.Ticker(f"{symbol}.NS")
    bs = ticker.balance_sheet
    cf = ticker.cashflow
    
    data = {}
    try:
        # Extracting specific rows for CCC and Coverage
        data['inventory'] = bs.loc['Inventory'].iloc[0] if 'Inventory' in bs.index else 0
        data['receivables'] = bs.loc['Receivables'].iloc[0] if 'Receivables' in bs.index else 0
        data['payables'] = bs.loc['Accounts Payable'].iloc[0] if 'Accounts Payable' in bs.index else 0
        data['ebitda'] = ticker.info.get('ebitda', 0)
        data['int_expense'] = ticker.info.get('interestExpense', 1)
        
        # Calculate CCC (Simplified)
        # DIO = (Inv / COGS) * 365 | DSO = (Rec / Rev) * 365
        # For free tier, we proxy with Rev as COGS is often missing
        # v10.15 FIX #3: guard against rev==1 fallback (info.get default)
        # which made CCC = (inv+rec-pay)*365 — produced 16,821 days for
        # EMAMIREAL. Clamp at ±500 days (real businesses top out around
        # 365 days for distressed inventory/receivables cycles).
        rev = ticker.info.get('totalRevenue', 0)
        if rev > 1000:   # real revenue (≥ ₹0.1 Cr in paise)
            raw = ((data['inventory'] + data['receivables'] - data['payables']) / rev) * 365
            # Clamp at ±500 days — tiny-rev distortions filtered
            if raw > 500.0:     ccc = 500.0
            elif raw < -500.0:  ccc = -500.0
            else:               ccc = raw
            data['ccc_days'] = round(ccc, 0)
        else:
            data['ccc_days'] = 0   # no real revenue data to compute meaningful CCC
    except:
        pass

if __name__ == "__main__":
    run_backfill()