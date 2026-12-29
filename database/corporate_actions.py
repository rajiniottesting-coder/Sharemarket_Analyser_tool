"""Split and bonus adjustment of the stored prices (v17.25).

NSE bhavcopies hold raw prices. On the ex-date of a 2:1 bonus a stock opens at
a third of its last close; to every reader of daily_prices that was a 67 % crash
(SBCL, 24-Dec-2026: -68.9 % in two weeks, RSI 19.8), and the outcome tracker
would have booked a stop-loss on a position that lost nothing.

Each run:
  1. BSE's list of corporate actions gives ex-date and ratio for the days not
     yet read. Yahoo's split list is the second source, asked only for a stock
     whose stored price really fell between two bars and that BSE did not name.
  2. An action is applied only when the stored prices show its jump: last close
     before / open on the ex-date must be nearer to the ratio than to 1. That
     is what prevents adjusting twice, or adjusting a wrong or cancelled action.
  3. Everything before the ex-date is restated in the new share unit: prices
     divided by the ratio, volumes multiplied, stored ATR divided; the levels
     of Gold picks made before the ex-date likewise. No percentage changes.
     A pick closed on or after the ex-date (a false stop) is re-opened and the
     tracker walks it again.
  4. If an open pick shows such a fall and no source answers, the tracker leaves
     it alone for this run instead of booking a stop.

Every decision is a row in corporate_action_log, so it can be checked or undone.
A demerger is not a split: BSE lists it without a ratio, so prices stay as they
are and the log line names the stock.
"""
from __future__ import annotations

import math
import re
import sqlite3
from datetime import date, datetime, timedelta

LOOKBACK_DAYS = 400            # the DB's own window
OVERLAP_DAYS = 10              # BSE list re-read this far back every run
MAX_MISMATCH = math.log(1.25)  # stored jump vs announced ratio
MIN_FACTOR = 1.04
GAP_ASK = 1.18                 # unexplained fall that is worth asking Yahoo about
GAP_ASK_OPEN = 1.10            # the same for a stock with an open pick
MAX_YAHOO = 60                 # look-ups per run, newest falls first
HOLD_DAYS = 4                  # how long an unanswered fall keeps a pick on hold

_DDL = """CREATE TABLE IF NOT EXISTS corporate_action_log (
    symbol TEXT, ex_date TEXT, exchange TEXT, factor REAL, source TEXT, detail TEXT,
    status TEXT, stored_ratio REAL, bars INTEGER DEFAULT 0, picks INTEGER DEFAULT 0,
    logged_on TEXT, PRIMARY KEY (symbol, ex_date, exchange))"""
# status: APPLIED · NO_JUMP (prices do not show it) · NO_SPLIT (asked, none known)
#         · UNCONFIRMED (no source answered) · DEMERGER


def parse_factor(purpose: str) -> float | None:
    """New shares per old share. 'Bonus issue 2:1' (2 new for 1 held) -> 3.0;
    'Stock  Split From Rs.10/- to Rs.2/-' -> 5.0; anything else -> None."""
    p = " ".join(str(purpose or "").split()).lower()
    if "bonus" in p and "debenture" not in p and "preference" not in p:
        m = re.search(r"(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", p)
        if m and float(m[1]) > 0 and float(m[2]) > 0:
            return 1 + float(m[1]) / float(m[2])
    if "split" in p or "sub-division" in p or "consolidation of shares" in p:
        n = re.search(r"from\s*(?:rs|re)?\.?\s*(\d+(?:\.\d+)?).*?to\s*(?:rs|re)?\.?\s*(\d+(?:\.\d+)?)", p)
        if n and float(n[1]) > 0 and float(n[2]) > 0:
            return float(n[1]) / float(n[2])
    return None


def _iso(x) -> str:
    s = str(x or "").strip()
    for f in ("%Y%m%d", "%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:11].strip(), f).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def fetch_bse_actions(client, start: date, end: date) -> list[dict] | None:
    """[{code, name, ex_date, factor, detail}] or None when BSE did not answer."""
    if client is None:
        return None
    out, d0 = {}, start
    while d0 <= end:
        d1 = min(d0 + timedelta(days=60), end)
        try:
            rows = client.actions(from_date=datetime.combine(d0, datetime.min.time()),
                                  to_date=datetime.combine(d1, datetime.min.time()), by_date="ex")
        except Exception as e:
            print(f"   ⚠️  BSE corporate actions not available ({type(e).__name__})")
            return None
        if not isinstance(rows, list):
            return None
        for r in rows:
            txt = " ".join(str(r.get("Purpose") or "").split())
            f, ex = parse_factor(txt), _iso(r.get("exdate") or r.get("Ex_date"))
            demerger = bool(re.search(r"spin ?off|demerger", txt, re.I))
            if not ex or (f is None and not demerger):
                continue
            k = (str(r.get("scrip_code")), ex)
            if k in out and f and out[k]["factor"] and txt not in out[k]["detail"]:
                out[k]["factor"] *= f               # split and bonus on one ex-date
                out[k]["detail"] += " + " + txt
            elif k not in out or (f and not out[k]["factor"]):
                out[k] = {"code": k[0], "name": str(r.get("short_name") or "").strip().upper(),
                          "ex_date": ex, "factor": f, "detail": txt}
        d0 = d1 + timedelta(days=1)
    return list(out.values())


def fetch_yahoo_splits(symbol: str) -> dict | None:
    """{ex-date: factor}; {} = Yahoo knows none; None = no answer."""
    try:
        import yfinance as yf
        h = yf.Ticker(f"{symbol}.NS").history(period="2y", interval="1d", auto_adjust=False, actions=True)
        if h is None or h.empty or "Stock Splits" not in h.columns:
            return None
        s = h["Stock Splits"]
        return {i.strftime("%Y-%m-%d"): float(v) for i, v in s[s > 0].items()}
    except Exception:
        return None


# ── stored prices ─────────────────────────────────────────────────────────────
def _jump(conn, symbol: str, exchange: str, ex_date: str):
    """(first bar on/after ex_date, last close before / its open) or None."""
    b = conn.execute("SELECT date, open, close FROM daily_prices WHERE symbol=? AND exchange=? AND date>=? "
                     "AND close>0 ORDER BY date LIMIT 1", (symbol, exchange, ex_date)).fetchone()
    a = conn.execute("SELECT close FROM daily_prices WHERE symbol=? AND exchange=? AND date<? "
                     "AND close>0 ORDER BY date DESC LIMIT 1", (symbol, exchange, ex_date)).fetchone()
    if not a or not b:
        return None
    return b[0], a[0] / (b[1] if b[1] and b[1] > 0 else b[2])


def shows_jump(ratio: float, factor: float) -> bool:
    off = abs(math.log(ratio / factor))
    return off < abs(math.log(ratio)) and off < MAX_MISMATCH


def price_falls(conn, since: str) -> list[tuple]:
    """NSE bars that opened far below the previous close: (symbol, date, ratio)."""
    return conn.execute("""
        WITH b AS (SELECT symbol, date, CASE WHEN open > 0 THEN open ELSE close END o,
                          LAG(close) OVER (PARTITION BY symbol ORDER BY date) p
                   FROM daily_prices WHERE exchange='NSE' AND close > 0)
        SELECT symbol, date, p / o FROM b WHERE date >= ? AND p > 0 AND p / o >= ?
        ORDER BY date DESC, p / o DESC""", (since, GAP_ASK_OPEN)).fetchall()


def _cols(conn, table: str) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _scale(conn, table: str, cols, factor: float, where: str, args, up=()) -> int:
    have = _cols(conn, table)
    sets = [f"{c} = {c} / :f" for c in cols if c in have] + [f"{c} = {c} * :f" for c in up if c in have]
    if not sets:
        return 0
    return conn.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE {where}", {"f": factor, **args}).rowcount


def _restate(conn, symbol: str, exchange: str, ex_bar: str, factor: float) -> tuple[int, int]:
    a = {"s": symbol, "x": exchange, "d": ex_bar}
    bars = _scale(conn, "daily_prices", ("open", "high", "low", "close", "prev_close", "week_high_52", "week_low_52"),
                  factor, "symbol=:s AND exchange=:x AND date<:d", a, up=("volume", "vol_50d_avg"))
    # The ex-date bar itself: a previous close still in the old unit.
    row = conn.execute("SELECT prev_close, close FROM daily_prices WHERE symbol=:s AND exchange=:x AND date=:d", a).fetchone()
    last = conn.execute("SELECT close FROM daily_prices WHERE symbol=:s AND exchange=:x AND date<:d AND close>0 "
                        "ORDER BY date DESC LIMIT 1", a).fetchone()
    if row and last and row[0] and row[1] and abs(math.log(row[0] / last[0])) > abs(math.log(row[0] / factor / last[0])):
        pc = row[0] / factor
        conn.execute("UPDATE daily_prices SET prev_close=?, day_chg_pct=? WHERE symbol=? AND exchange=? AND date=?",
                     (pc, round((row[1] / pc - 1) * 100, 2), symbol, exchange, ex_bar))
    if exchange != "NSE":
        return bars, 0
    _scale(conn, "technical_indicators", ("sma_20", "sma_50", "sma_200", "ema_12", "ema_26", "macd", "macd_signal",
           "macd_hist", "atr_14", "vwap", "bb_upper", "bb_lower", "support1", "support2", "resist1", "resist2"),
           factor, "symbol=:s AND date<:d", a)
    if not _cols(conn, "gold_recommendations") or not _cols(conn, "gold_outcomes"):
        return bars, 0
    w = "symbol=:s AND recommendation_date<:d"
    picks = _scale(conn, "gold_recommendations", ("cmp_at_recommendation", "entry_low", "entry_high", "stop_loss",
                   "original_stop_loss", "t1", "t2", "t3", "cfv"), factor, w, a)
    if picks:
        px = ("outcome_price", "current_price", "trailing_sl_price", "peak_price_seen",
              "shadow_peak_price", "shadow_stop_price", "shadow_exit_price")
        _scale(conn, "gold_outcomes", px, factor, w + " AND outcome_type<>'OPEN' AND outcome_date<>'' AND outcome_date<:d", a)
        # Closed on or after the ex-date on unadjusted prices: walk it again.
        conn.execute("UPDATE gold_outcomes SET outcome_type='OPEN', outcome_date='', outcome_price=0, days_to_outcome=0 "
                     f"WHERE {w} AND outcome_type<>'OPEN' AND outcome_date>=:d", a)
        if "shadow_status" in _cols(conn, "gold_outcomes"):
            conn.execute(f"UPDATE gold_outcomes SET shadow_status='OPEN' WHERE {w} "
                         "AND (outcome_type='OPEN' OR shadow_exit_date>=:d OR shadow_status='OPEN')", a)
        if _cols(conn, "gold_continuation"):        # re-seeded by the tracker
            conn.execute(f"DELETE FROM gold_continuation WHERE {w}", a)
    return bars, picks


def _log(conn, sym, ex, exch, factor, source, detail, status, ratio, bars=0, picks=0, today=""):
    conn.execute("INSERT OR REPLACE INTO corporate_action_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (sym, ex, exch, factor, source, detail, status,
                  round(ratio, 4) if ratio else None, bars, picks, today))


def _scrip_index(conn):
    """BSE code / ISIN / ticker -> stored (symbol, exchange), from one pass over the bars."""
    code, isin, code_isin, ticker = {}, {}, {}, {}
    for s, x, c, i in conn.execute("SELECT DISTINCT symbol, exchange, bse_code, isin FROM daily_prices"):
        c = str(c or "").split(".")[0].strip()
        ticker.setdefault(s, set()).add((s, x))
        if c:
            code.setdefault(c, set()).add((s, x))
        if len(str(i or "")) == 12:
            isin.setdefault(i, set()).add((s, x))
            if c:
                code_isin.setdefault(c, set()).add(i)
    return code, isin, code_isin, ticker


def _series_of(index, code: str, name: str) -> list[tuple[str, str]]:
    """Every stored series of a BSE scrip: by BSE code, then ISIN (a split changes it), then ticker."""
    by_code, by_isin, code_isin, ticker = index
    out = set(by_code.get(code, ()))
    for i in code_isin.get(code, ()):
        out |= by_isin[i]
    if name and not any(x == "NSE" for _, x in out):
        out |= ticker.get(name, set())
    return sorted(out)


def run_corporate_actions(conn, bse_client=None, today: date | None = None, yahoo=fetch_yahoo_splits) -> dict:
    """Find and apply new splits / bonuses. Commits. {'applied', 'hold', 'lines', 'rows'}."""
    today = today or date.today()
    iso, lines, rows = today.strftime("%Y-%m-%d"), [], []
    conn.execute(_DDL)
    seen = {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT symbol, ex_date, exchange, status FROM corporate_action_log")}
    last = conn.execute("SELECT MAX(date) FROM daily_prices WHERE exchange='NSE'").fetchone()[0]
    if not last:
        return {"applied": 0, "hold": set(), "lines": [], "rows": []}
    first_run = not conn.execute("SELECT 1 FROM corporate_action_log WHERE source='BSE' LIMIT 1").fetchone()
    start = datetime.strptime(last, "%Y-%m-%d").date() - timedelta(days=LOOKBACK_DAYS if first_run else OVERLAP_DAYS)
    since = start.strftime("%Y-%m-%d")

    def handle(sym, exch, ex, factor, source, detail):
        if seen.get((sym, ex, exch)) in ("APPLIED", "NO_JUMP"):
            return None
        j = _jump(conn, sym, exch, ex)
        if j is None:                       # no bar yet on or after the ex-date
            return None
        ok = shows_jump(j[1], factor)
        bars, picks = _restate(conn, sym, exch, j[0], factor) if ok else (0, 0)
        st = "APPLIED" if ok else "NO_JUMP"
        _log(conn, sym, ex, exch, factor, source, detail, st, j[1], bars, picks, iso)
        seen[(sym, ex, exch)] = st
        rows.append(dict(symbol=sym, exchange=exch, ex_date=ex, factor=factor, source=source, detail=detail,
                         status=st, stored_ratio=j[1], bars=bars, picks=picks))
        return ok

    acts = fetch_bse_actions(bse_client, start, datetime.strptime(last, "%Y-%m-%d").date())
    demergers = set()
    index = _scrip_index(conn) if acts else None
    for a in sorted(acts or [], key=lambda r: r["ex_date"]):
        for sym, exch in _series_of(index, a["code"], a["name"]):
            if a["factor"] is None:
                demergers.add((sym, a["ex_date"]))
                if (sym, a["ex_date"], exch) not in seen and exch == "NSE":
                    _log(conn, sym, a["ex_date"], exch, None, "BSE", a["detail"], "DEMERGER", None, today=iso)
                    seen[(sym, a["ex_date"], exch)] = "DEMERGER"
                    lines.append(f"   ⚠️  {sym}: {a['detail']} on {a['ex_date']} — prices left as they are")
            elif a["factor"] >= MIN_FACTOR or a["factor"] < 1 / MIN_FACTOR:
                handle(sym, exch, a["ex_date"], a["factor"], "BSE", a["detail"])

    open_syms = set()
    if _cols(conn, "gold_outcomes"):
        open_syms = {r[0] for r in conn.execute("SELECT symbol FROM gold_outcomes WHERE outcome_type='OPEN'")}
    hold, asked = set(), {}
    for sym, d, ratio in price_falls(conn, since):
        if ratio < GAP_ASK and sym not in open_syms:
            continue
        if seen.get((sym, d, "NSE")) in ("APPLIED", "NO_JUMP", "NO_SPLIT", "DEMERGER") or (sym, d) in demergers:
            continue
        if sym not in asked:
            if len(asked) >= MAX_YAHOO and sym not in open_syms:
                continue
            asked[sym] = yahoo(sym)
        ans = asked[sym]
        if ans is None:
            _log(conn, sym, d, "NSE", None, "none", "no source answered", "UNCONFIRMED", ratio, today=iso)
            if sym in open_syms and (today - datetime.strptime(d, "%Y-%m-%d").date()).days <= HOLD_DAYS:
                hold.add(sym)
            continue
        near = [k for k in ans if abs((datetime.strptime(k, "%Y-%m-%d") - datetime.strptime(d, "%Y-%m-%d")).days) <= 3]
        if near and handle(sym, "NSE", d, ans[near[0]], "Yahoo", f"split {ans[near[0]]:g} on {near[0]}"):
            continue
        _log(conn, sym, d, "NSE", None, "Yahoo", "no split or bonus known", "NO_SPLIT", ratio, today=iso)
    conn.commit()

    nse = [r for r in rows if r["exchange"] == "NSE" and r["status"] == "APPLIED"]
    n = len([r for r in rows if r["status"] == "APPLIED"])
    if n:
        names = ", ".join(f"{r['symbol']} ×{r['factor']:g} ({r['ex_date']})" for r in sorted(nse, key=lambda r: r["ex_date"], reverse=True)[:12])
        lines.insert(0, f"✂️  Splits / bonuses: {len(nse)} NSE stock(s) restated in the new share unit: {names}"
                        + (" …" if len(nse) > 12 else ""))
        p = [r for r in nse if r["picks"]]
        if p:
            lines.append("✂️  Gold pick levels restated too (no % changes): " + ", ".join(r["symbol"] for r in p))
    elif acts is not None:
        lines.append(f"✂️  Splits / bonuses: none new since {since}")
    if acts is None:
        lines.append(f"   ⚠️  BSE's list of splits / bonuses not available — asked Yahoo for {len(asked)} stock(s) with a sharp fall")
    if hold:
        lines.append("   ⚠️  Sharp fall with no answer yet on split / bonus — not walked by the tracker in this run: "
                     + ", ".join(sorted(hold)))
    return {"applied": n, "hold": hold, "lines": lines, "rows": rows}


def symbols_on_hold(conn, today: date | None = None) -> set:
    """Open picks whose latest sharp fall no source has explained yet."""
    if not _cols(conn, "corporate_action_log"):
        return set()
    lo = ((today or date.today()) - timedelta(days=HOLD_DAYS)).strftime("%Y-%m-%d")
    return {r[0] for r in conn.execute(
        "SELECT symbol FROM corporate_action_log WHERE status='UNCONFIRMED' AND ex_date>=?", (lo,))}


def factor_since(conn, symbol: str, day: str) -> float:
    """Product of the ratios applied after `day`: converts an old price note to today's unit."""
    if not _cols(conn, "corporate_action_log"):
        return 1.0
    f = 1.0
    for (x,) in conn.execute("SELECT factor FROM corporate_action_log WHERE symbol=? AND exchange='NSE' "
                             "AND status='APPLIED' AND ex_date>?", (symbol, day)):
        f *= x
    return f
