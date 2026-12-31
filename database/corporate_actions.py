"""Split, bonus and demerger adjustment of the stored prices (v17.25).

NSE bhavcopies hold raw prices. On the ex-date of a 2:1 bonus a stock opens at a
third of its last close; to every reader of daily_prices that was a 67 % crash
(SBCL, 24-Dec-2026: -68.9 % in two weeks, RSI 19.8), and the outcome tracker
would have booked a stop-loss on a position that lost nothing.

Source: NSE's own corporate-action file (ingestion/nse_daily_reports). Yahoo was
tried first on the real database (run 52473538281) and is not good enough: it
does not know SBCL's bonus and gives 5 instead of 20 for BOSCHLTD (split and
bonus on one day). BSE's list came back empty on GitHub.

  1. All actions of one stock on one ex-date are multiplied. Entries NSE took back
     (moved or reworded: no longer in its later files) are left out.
  2. Is it in the prices? The opening jump on the ex-date (last close before / open)
     must fit the ratio, see fits(). That prevents adjusting twice and adjusting a
     moved date. A small bonus can hide behind a strong opening (ORIENTTECH, 1:10,
     5-Jan-2026: opened 4 % higher), so an entry that NSE's last file before the
     ex-date still lists also counts when the rest is a normal day's move.
  3. Everything before the ex-date is restated in the new share unit: prices
     divided by the ratio, volumes multiplied, stored ATR and earnings per share
     divided; the levels of Gold picks made before it likewise. No percentage
     changes. A pick closed on or after the ex-date (a false stop) is re-opened
     and walked again.
  4. A demerger names no ratio: the opening jump itself is taken, because the
     holder received the rest as shares of the new company. The same for a scheme
     of arrangement or a capital reduction, but only beyond any normal day's move.
  5. A rights issue: last close / theoretical ex-rights price, because the holder
     received the rights (SADHNANIQ, 8 new for 1 at Re 1: 5.61 -> 1.66).
  6. If an open pick falls sharply and NSE's file has not been read for those
     days, the tracker leaves it alone for this run instead of booking a stop.
  7. The previous close in the ex-date's own bhavcopy is still in the old unit;
     ex_day hands the right one to the screener, whose circuit filter would
     otherwise drop the stock that day.

Every decision is a row in corporate_action_log, so it can be checked or undone.
NSE names only: a share listed on BSE alone is not covered (and never reaches
the top 100, see CLAUDE.md §16).
"""
from __future__ import annotations

import math
import re
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta

MAX_MISMATCH = math.log(1.25)  # one night's real move beside the ratio (NSE's widest price band is 20 %)
MIN_FACTOR = 1.04
DEMERGER_MIN = 1.05            # also for rights
UNNAMED_MIN = 1.20             # scheme of arrangement, capital reduction: could mean anything
REVISED_DAYS = 10              # the same action again within so many days is a moved date
SHARP_FALL = 1.10              # an open pick opening this far below its last close
ADJACENT_DAYS = 7              # bars further apart say nothing about one night
HOLD_DAYS = 6

_DDL = """CREATE TABLE IF NOT EXISTS corporate_action_log (
    symbol TEXT, ex_date TEXT, exchange TEXT, factor REAL, source TEXT, detail TEXT,
    status TEXT, stored_ratio REAL, bars INTEGER DEFAULT 0, picks INTEGER DEFAULT 0,
    logged_on TEXT, PRIMARY KEY (symbol, ex_date, exchange))"""
# status: APPLIED · NO_JUMP (the prices do not show it) · UNCONFIRMED (pick on hold)

_NUM = r"(\d+(?:\.\d+)?)"
_FACE = re.compile(rf"(?:FV|FACE\s*VAL|SPLIT|SPLT|SUB.?DIV|CONSOL).*?(?:FRM|FROM)\s*(?:R[SE])?\.?\s*{_NUM}\s*(?:/-)?.*?TO\s*(?:R[SE])?\.?\s*{_NUM}")
_BONUS = re.compile(rf"\bBONUS\b[^:\d]*{_NUM}\s*:\s*{_NUM}")
_RIGHTS = re.compile(rf"\b(?:RIGHTS?|RGHTS?)\b[^:\d]*{_NUM}\s*:\s*{_NUM}(?:.*?(?:PRM|PREM\w*)\D*?(\.?\d+(?:\.\d+)?))?")


def parse_factor(purpose: str) -> float | None:
    """New shares per old share. 'BONUS 2:1' (2 new for 1 held) -> 3.0; 'FVSPLT FRM
    RS 10 TO RS 2' -> 5.0; both in one text multiply; anything else -> None."""
    p = " ".join(str(purpose or "").upper().split())
    f, found = 1.0, False
    m = _BONUS.search(p)
    if m and float(m[1]) > 0 and float(m[2]) > 0 and not re.search(r"DEBENTURE|PREFERENCE|NCRPS|NCD", p):
        f, found = f * (1 + float(m[1]) / float(m[2])), True
    m = _FACE.search(p)
    if m and float(m[1]) > 0 and float(m[2]) > 0:
        f, found = f * float(m[1]) / float(m[2]), True
    return f if found else None


def parse_rights(purpose: str) -> tuple[float, float] | None:
    """(new shares per share held, premium): 'RIGHTS 3:5 @PRM RS 45' -> (0.6, 45.0)."""
    m = _RIGHTS.search(re.sub(r"\bR[SE]\.(?=\s*\d)", "RS ", " ".join(str(purpose or "").upper().split())))
    return (float(m[1]) / float(m[2]), float(m[3] or 0)) if m and float(m[1]) > 0 and float(m[2]) > 0 else None


def rights_factor(rights: tuple[float, float], close: float, jump: float) -> float:
    """Last close / theoretical ex-rights price. The face value is not in the text;
    of the usual ones, the one that fits the stored opening best is taken."""
    n, prem = rights
    return min((close * (1 + n) / (close + n * (prem + fv)) for fv in (1, 2, 5, 10)), key=lambda f: abs(math.log(jump / f)))


def announced(conn) -> dict:
    """(symbol, ex-date) -> {factor, rights, unnamed, detail, confirmed}. confirmed =
    NSE's last file before the ex-date still listed it."""
    groups = {}
    for s, d, p, seen in conn.execute("SELECT symbol, ex_date, purpose, last_seen FROM nse_corporate_actions ORDER BY symbol, ex_date, purpose"):
        groups.setdefault((s, d), []).append((p, seen))
    read = [r[0] for r in conn.execute("SELECT day FROM nse_report_days WHERE actions > 0 ORDER BY day")]
    out = {}
    for (s, d), items in groups.items():
        newest = max(seen for _, seen in items)
        f, rights, unnamed, text = None, None, 0.0, []
        for p, seen in items:
            if seen < newest:                   # reworded or taken back since
                continue
            x, rt = parse_factor(p), parse_rights(p)
            if x is not None:
                f = (f or 1.0) * x
            elif rt:
                rights = rt
            elif "DEMERGER" in p:
                unnamed = DEMERGER_MIN
            elif re.search(r"SCHEME OF ARR|SCH(?:EME)? OF AMAL|CAPITAL REDUC", p):
                unnamed = unnamed or UNNAMED_MIN
            else:
                continue
            text.append(p)
        if text:
            k = bisect_left(read, d)
            last_file = read[k - 1] if k else ""
            out[(s, d)] = dict(factor=f, rights=rights, unnamed=unnamed, detail=" + ".join(text),
                               confirmed=bool(last_file) and newest >= last_file and _days(last_file, d) <= HOLD_DAYS)
    return out


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


# ── stored prices ─────────────────────────────────────────────────────────────
def _jump(conn, symbol: str, exchange: str, ex_date: str):
    """(first bar on/after ex_date, last close before / its open, that close, its date) or None."""
    b = conn.execute("SELECT date, open, close FROM daily_prices WHERE symbol=? AND exchange=? AND date>=? "
                     "AND close>0 ORDER BY date LIMIT 1", (symbol, exchange, ex_date)).fetchone()
    a = conn.execute("SELECT close, date FROM daily_prices WHERE symbol=? AND exchange=? AND date<? "
                     "AND close>0 ORDER BY date DESC LIMIT 1", (symbol, exchange, ex_date)).fetchone()
    if not a or not b:
        return None
    return b[0], a[0] / (b[1] if b[1] and b[1] > 0 else b[2]), a[0], a[1]


def fits(ratio: float, factor: float, gap: bool = False, confirmed: bool = False) -> bool:
    """Is the announced factor in the stored prices? ratio = last close before / open.
    Neighbouring trading days: the rest must be a normal day's move, and the ratio
    must explain the jump better than nothing does, or be confirmed by NSE's last file.
    gap = trading days are missing in between (the stock was in another series, RNBDENIMS
    2-Apr-2026): the rest may be any size."""
    off = abs(math.log(ratio / factor))
    return (gap or off < MAX_MISMATCH) and (confirmed or off < abs(math.log(ratio)))


def price_falls(conn, since: str, at_least: float) -> list[tuple]:
    """NSE bars that opened far below the close of the trading day before."""
    return conn.execute("""
        WITH b AS (SELECT symbol, date, CASE WHEN open > 0 THEN open ELSE close END o,
                          LAG(close) OVER w p, LAG(date) OVER w d0
                   FROM daily_prices WHERE exchange='NSE' AND close > 0
                   WINDOW w AS (PARTITION BY symbol ORDER BY date))
        SELECT symbol, date, p / o FROM b WHERE date >= ? AND p > 0 AND p / o >= ?
           AND julianday(date) - julianday(d0) <= ?
        ORDER BY date DESC, p / o DESC""", (since, at_least, ADJACENT_DAYS)).fetchall()


def _cols(conn, table: str) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _scale(conn, table: str, cols, factor: float, where: str, args, up=()) -> int:
    have = _cols(conn, table)
    sets = [f"{c} = {c} / :f" for c in cols if c in have] + [f"{c} = {c} * :f" for c in up if c in have]
    if not sets:
        return 0
    return conn.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE {where}", {"f": factor, **args}).rowcount


def _eps_unit(conn, symbol: str, ex_bar: str, factor: float, old_close=None) -> None:
    """Earnings and price per share fetched before the ex-date (kept up to 7 days in
    symbol_master: 'date|eps=…|mcap=…|pe=…|px=…'): left in the old unit they would triple
    the fair value. Fetched on the ex-date itself, before the opening, they can still be in
    old shares; the price tells (v17.26.2)."""
    row = conn.execute("SELECT updated_on FROM symbol_master WHERE symbol=?", (symbol,)).fetchone() if _cols(conn, "symbol_master") else None
    m = re.match(r"(\d{4}-\d\d-\d\d)(.*\|eps=)(-?[\d.]+)(.*)$", str(row[0] or "")) if row else None
    if not m:
        return
    px = re.search(r"\|px=([\d.]+)", m[4])
    px = float(px[1]) if px else 0
    old_unit = px > 0 and (old_close or 0) > 0 and abs(math.log(px / old_close)) < abs(math.log(px * factor / old_close))
    if m[1] < ex_bar or (m[1] == ex_bar and old_unit):
        rest = re.sub(r"\|px=[\d.]+", f"|px={px / factor:.4f}", m[4])
        conn.execute("UPDATE symbol_master SET updated_on=? WHERE symbol=?", (f"{m[1]}{m[2]}{float(m[3]) / factor:.4f}{rest}", symbol))


def _fix_prev_close(conn, symbol, exchange, ex_bar, old, new) -> None:
    """The ex-date bar itself: its previous close may still be in the old unit."""
    row = conn.execute("SELECT prev_close, close FROM daily_prices WHERE symbol=? AND exchange=? AND date=?",
                       (symbol, exchange, ex_bar)).fetchone()
    if row and row[0] and row[1] and abs(math.log(row[0] / old)) < abs(math.log(row[0] / new)):
        conn.execute("UPDATE daily_prices SET prev_close=?, day_chg_pct=? WHERE symbol=? AND exchange=? AND date=?",
                     (new, round((row[1] / new - 1) * 100, 2), symbol, exchange, ex_bar))


def _restate(conn, symbol: str, exchange: str, ex_bar: str, factor: float) -> tuple[int, int]:
    a = {"s": symbol, "x": exchange, "d": ex_bar}
    old_close = conn.execute("SELECT close FROM daily_prices WHERE symbol=:s AND exchange=:x AND date<:d AND close>0 "
                             "ORDER BY date DESC LIMIT 1", a).fetchone()
    bars = _scale(conn, "daily_prices", ("open", "high", "low", "close", "prev_close", "week_high_52", "week_low_52"),
                  factor, "symbol=:s AND exchange=:x AND date<:d", a, up=("volume", "vol_50d_avg"))
    if old_close:
        _fix_prev_close(conn, symbol, exchange, ex_bar, old_close[0], old_close[0] / factor)
    if exchange != "NSE":
        return bars, 0
    _eps_unit(conn, symbol, ex_bar, factor, old_close and old_close[0])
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


def _log(conn, sym, ex, exch, factor, detail, status, ratio, bars=0, picks=0, today=""):
    conn.execute("INSERT OR REPLACE INTO corporate_action_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (sym, ex, exch, factor, "NSE", detail, status,
                  round(ratio, 4) if ratio else None, bars, picks, today))


def _bse_twins(conn, symbols: set) -> dict:
    """NSE symbol -> its rows on other exchanges, matched by ISIN (a split changes it)."""
    if not symbols:
        return {}
    isin_nse, others = {}, {}
    for s, x, i in conn.execute("SELECT DISTINCT symbol, exchange, isin FROM daily_prices WHERE length(isin)=12"):
        if x == "NSE":
            if s in symbols:
                isin_nse[i] = s
        else:
            others.setdefault(i, set()).add((s, x))
    out = {}
    for i, s in isin_nse.items():
        out.setdefault(s, set()).update(others.get(i, ()))
    return out


def run_corporate_actions(conn, today: date | None = None) -> dict:
    """Apply what NSE's file announced and is not applied yet. Commits.
    {'applied', 'hold', 'lines', 'rows', 'ex_day'}; ex_day = NSE symbol -> previous
    close in the new unit, for stocks whose ex-date is the newest stored day."""
    iso, rows, lines = (today or date.today()).strftime("%Y-%m-%d"), [], []
    from ingestion.nse_daily_reports import ensure_tables
    ensure_tables(conn)
    conn.execute(_DDL)
    last = conn.execute("SELECT MAX(date) FROM daily_prices WHERE exchange='NSE'").fetchone()[0]
    if not last:
        return {"applied": 0, "hold": set(), "lines": [], "rows": [], "ex_day": {}}
    days = [r[0] for r in conn.execute("SELECT DISTINCT date FROM daily_prices WHERE exchange='NSE' ORDER BY date")]
    seen = {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT symbol, ex_date, exchange, status FROM corporate_action_log")}
    ann = announced(conn)
    todo = {k: v for k, v in ann.items() if days[0] < k[1] <= last
            and (v["factor"] is None or not 1 / MIN_FACTOR < v["factor"] < MIN_FACTOR)
            and seen.get((*k, "NSE")) not in ("APPLIED", "NO_JUMP")}
    twins = _bse_twins(conn, {s for s, _ in todo})
    for (sym, ex), a in sorted(todo.items(), key=lambda r: r[0][1]):
        for s, exch in [(sym, "NSE"), *sorted(twins.get(sym, ()))]:
            if seen.get((s, ex, exch)) in ("APPLIED", "NO_JUMP"):
                continue
            j = _jump(conn, s, exch, ex)
            if j is None:                       # no bar yet on or after the ex-date
                continue
            bar, ratio, close, before = j
            gap = bisect_left(days, bar) - bisect_right(days, before) > 0
            f, sure = a["factor"], a["confirmed"]
            if a["rights"]:                     # with a split on the same day: on the split price
                r_ = rights_factor(a["rights"], close / (f or 1.0), ratio / (f or 1.0))
                f = (f or 1.0) * r_ if r_ >= DEMERGER_MIN else f
            if f is not None:
                ok = fits(ratio, f, gap, sure)
            else:                               # demerger …: the opening jump itself
                f, m = ratio, a["unnamed"]
                ok = m > 0 and (ratio >= m or (m == UNNAMED_MIN and ratio <= 1 / m))
            if ok and any(o_ex != ex and abs(_days(o_ex, ex)) <= REVISED_DAYS and det == a["detail"] for o_ex, det in conn.execute(
                    "SELECT ex_date, detail FROM corporate_action_log WHERE symbol=? AND exchange=? AND status='APPLIED'", (s, exch))):
                ok = False                      # the same action, date moved
            bars, picks = _restate(conn, s, exch, bar, f) if ok else (0, 0)
            st = "APPLIED" if ok else "NO_JUMP"
            _log(conn, s, ex, exch, f, a["detail"], st, ratio, bars, picks, iso)
            rows.append(dict(symbol=s, exchange=exch, ex_date=ex, factor=f, detail=a["detail"], status=st,
                             stored_ratio=ratio, bars=bars, picks=picks, gap=gap, confirmed=sure, bar=bar, before=before))

    # Ex-date = newest day. A second run on that day has saved the raw bar again.
    ex_day = {}
    lo = days[max(0, len(days) - 2 - HOLD_DAYS)]
    for s, exch, ex, f in conn.execute("SELECT symbol, exchange, ex_date, factor FROM corporate_action_log WHERE status='APPLIED' "
                                       "AND ex_date>=?", (lo,)).fetchall():
        j = _jump(conn, s, exch, ex)
        if j and j[0] == last:
            _fix_prev_close(conn, s, exch, last, j[2] * f, j[2])
            if exch == "NSE":
                ex_day[s] = j[2]

    # Open picks with a sharp fall while NSE's file for those days is missing.
    hold = set()
    open_syms = ({r[0] for r in conn.execute("SELECT symbol FROM gold_outcomes WHERE outcome_type='OPEN'")}
                 if _cols(conn, "gold_outcomes") else set())
    lo = (datetime.strptime(last, "%Y-%m-%d") - timedelta(days=HOLD_DAYS)).strftime("%Y-%m-%d")
    conn.execute("DELETE FROM corporate_action_log WHERE status='UNCONFIRMED'")
    for sym, d, ratio in price_falls(conn, lo, SHARP_FALL) if open_syms else []:
        if sym not in open_syms or conn.execute("SELECT 1 FROM corporate_action_log WHERE symbol=? AND ex_date=? AND "
                                                "exchange='NSE'", (sym, d)).fetchone():
            continue
        known = conn.execute("SELECT COUNT(*) FROM nse_report_days WHERE actions > 0 AND day BETWEEN date(?, '-6 days') AND ?",
                             (d, d)).fetchone()[0]
        if not known:
            hold.add(sym)
            _log(conn, sym, d, "NSE", None, "NSE file not read yet", "UNCONFIRMED", ratio, today=iso)
    conn.commit()

    nse = sorted((r for r in rows if r["exchange"] == "NSE" and r["status"] == "APPLIED"), key=lambda r: r["ex_date"], reverse=True)
    if nse:
        lines.append(f"✂️  Splits / bonuses: {len(nse)} NSE stock(s) restated in the new share unit: "
                     + ", ".join(f"{r['symbol']} ×{r['factor']:.3g} ({r['ex_date']})" for r in nse[:12]) + (" …" if len(nse) > 12 else ""))
        p = [r["symbol"] for r in nse if r["picks"]]
        if p:
            lines.append("✂️  Levels of Gold picks restated too (no % changes): " + ", ".join(p))
    else:
        lines.append("✂️  Splits / bonuses: nothing new")
    if hold:
        lines.append("   ⚠️  Sharp fall, and NSE's file of splits / bonuses could not be read — not walked by the tracker in this run: "
                     + ", ".join(sorted(hold)))
    return {"applied": sum(r["status"] == "APPLIED" for r in rows), "hold": hold, "lines": lines, "rows": rows, "ex_day": ex_day}


def symbols_on_hold(conn) -> set:
    """Open picks whose sharp fall could not be checked in this run."""
    if not _cols(conn, "corporate_action_log"):
        return set()
    return {r[0] for r in conn.execute("SELECT symbol FROM corporate_action_log WHERE status='UNCONFIRMED'")}


def share_factors(conn, since: str) -> dict:
    """symbol -> new shares per old share from the splits and bonuses applied since
    `since` (v17.26.1). Not the logged price factor: a rights issue also brings money
    into the company and a demerger takes a business out, so there it is no share count."""
    if not _cols(conn, "corporate_action_log"):
        return {}
    out = {}
    for sym, detail in conn.execute("SELECT symbol, detail FROM corporate_action_log WHERE exchange='NSE' "
                                    "AND status='APPLIED' AND ex_date>=?", (since,)):
        f = 1.0
        for part in str(detail or "").split(" + "):
            f *= parse_factor(part) or 1.0
        if f != 1.0:
            out[sym] = out.get(sym, 1.0) * f
    return out


def factor_since(conn, symbol: str, day: str) -> float:
    """Product of the ratios applied after `day`: converts an old price note to today's unit."""
    if not _cols(conn, "corporate_action_log"):
        return 1.0
    f = 1.0
    for (x,) in conn.execute("SELECT factor FROM corporate_action_log WHERE symbol=? AND exchange='NSE' "
                             "AND status='APPLIED' AND ex_date>?", (symbol, day)):
        f *= x
    return f
