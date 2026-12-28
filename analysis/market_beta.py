"""Market beta (v17.23).

Up to v17.22.5 the "beta" on every sheet was `std(daily returns) x 15`, a
volatility figure on a scale where almost every stock came out below 0.8
(1,884 of 1,912 dashboard rows, Jul-Nov 2026). Each of those stocks collected
the "defensive" Storm +2 and Safety +5, and the DCF discount rate sat on its
10 % floor for 1,881 of the 1,912.

Now: slope of the stock's daily return on the Nifty 50's, last 252 trading
days, same-day plus previous-day coefficient (Dimson: thinly traded stocks
react late, and a same-day slope alone would call them defensive), pulled one
third of the way to 1.0 (Blume). One definition, used everywhere.

Under MIN_PAIRS usable days there is no beta: the sheet shows "—" and every
consumer falls back to 1.0, the market average.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

WINDOW, MIN_PAIRS = 252, 60
MAX_JUMP = 0.25               # daily_prices is not split/bonus adjusted
BETA_MIN, BETA_MAX = 0.2, 3.0
COLUMN = "beta_1y"            # weekly_momentum; the old beta_90d is no longer read


def compute_beta(dates, closes, market: pd.Series | None) -> float | None:
    """`market` = daily market returns indexed by 'YYYY-MM-DD'."""
    if market is None or len(market) == 0:
        return None
    c = pd.Series(np.asarray(closes, float), index=[str(d)[:10] for d in dates])
    c = c[c > 0]
    c = c[~c.index.duplicated(keep="last")].reindex(market.index)
    r = c / c.shift(1) - 1            # no fill: a missing bar gives no return
    x = pd.DataFrame({"r": r, "m0": market, "m1": market.shift(1)}).dropna()
    x = x[x["r"].abs() <= MAX_JUMP].tail(WINDOW)
    if len(x) < MIN_PAIRS or x["m0"].std() < 1e-6:
        return None
    a = np.column_stack([np.ones(len(x)), x["m0"], x["m1"]])
    coef = np.linalg.lstsq(a, x["r"].to_numpy(), rcond=None)[0]
    beta = 0.67 * (coef[1] + coef[2]) + 0.33
    return round(float(min(max(beta, BETA_MIN), BETA_MAX)), 2) if np.isfinite(beta) else None


def _nifty_returns() -> pd.Series | None:
    try:
        import yfinance as yf
        h = yf.Ticker("^NSEI").history(period="2y", interval="1d")
        c = h["Close"].dropna()
        c.index = [d.strftime("%Y-%m-%d") for d in c.index]
        return c[~c.index.duplicated(keep="last")].pct_change().dropna()
    except Exception:
        return None


def _db_market_returns(conn) -> pd.Series | None:
    """Fallback: mean return of the 50 NSE stocks with the highest turnover."""
    from ingestion.allowlist_maintainer import _is_fund_or_index
    df = pd.read_sql(
        "SELECT symbol, date, close, volume FROM daily_prices WHERE exchange='NSE' AND close > 0 "
        "AND date >= (SELECT date(MAX(date), '-400 days') FROM daily_prices)", conn)
    if df.empty:
        return None
    df["date"] = df["date"].astype(str).str[:10]
    df["turn"] = df["close"] * df["volume"]
    top = [s for s in df.groupby("symbol")["turn"].sum().sort_values(ascending=False).index[:120]
           if not _is_fund_or_index(s, "")][:50]
    c = df[df["symbol"].isin(top)].drop_duplicates(["symbol", "date"]).pivot(
        index="date", columns="symbol", values="close").sort_index()
    r = c / c.shift(1) - 1
    return r.where(r.abs() <= MAX_JUMP).mean(axis=1).dropna()


def load_market_returns(conn) -> tuple[pd.Series | None, str]:
    """(returns, source). The Nifty is used only if it covers the stored days."""
    try:
        days = {str(r[0])[:10] for r in conn.execute(
            "SELECT DISTINCT date FROM daily_prices WHERE exchange='NSE' "
            "AND date >= (SELECT date(MAX(date), '-365 days') FROM daily_prices)")}
    except Exception:
        days = set()
    if len(days) < MIN_PAIRS:
        return None, "fewer than 60 stored days"
    n = _nifty_returns()
    if n is not None and len(days & set(n.index)) >= 0.8 * len(days):
        return n, "Nifty 50"
    try:
        return _db_market_returns(conn), "50 most-traded NSE stocks (Nifty 50 not available)"
    except Exception as e:
        return None, f"no market series ({e})"


def ensure_column(conn) -> None:
    """NULL, not 0, until computed: 'not known' must never read as 'low risk'."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(weekly_momentum)")}
    if have and COLUMN not in have:
        conn.execute(f"ALTER TABLE weekly_momentum ADD COLUMN {COLUMN} REAL")
        conn.commit()


def stored_beta(conn, symbol: str) -> float | None:
    row = conn.execute(f"SELECT {COLUMN} FROM weekly_momentum WHERE symbol=? "
                       "ORDER BY date DESC LIMIT 1", (symbol,)).fetchone()
    return round(float(row[0]), 2) if row and row[0] else None
