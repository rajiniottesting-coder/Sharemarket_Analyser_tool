"""Delivery % history in daily_prices (v17.23).

save_to_database() dropped the delivery file, so every bar the daily run stored
had delivery_pct = 0 (= unknown); only the one-off backfill wrote real values.
The funnel was not affected (it merges today's file in memory), but nothing
could use delivery history. New days now store it, and refill_delivery()
downloads the days that lack it: self-healing, no migration marker, so a day
whose file was late or was gap-filled is picked up by the next run.

CLI (used by the factor study on its own copy of the DB):
    python3 -m database.delivery_history --db market_data.db
"""
from __future__ import annotations

import sqlite3
import time

import pandas as pd

_SERIES_RANK = {"EQ": 0, "BE": 1, "BZ": 2, "SM": 3, "ST": 4}
MIN_DAY_SHARE = 0.5      # a day counts as filled when half its NSE rows have a value


def delivery_map(df) -> dict:
    """{symbol: delivery %} from sec_bhavdata_full or MTO rows. One row per
    symbol (EQ before BE before the rest); '-' and out-of-range are left out."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}
    d = df.copy()
    d.columns = [str(c).lower().strip().replace(" ", "_") for c in d.columns]
    d = d.rename(columns={"deliv_per": "delivery_pct"})
    if not {"symbol", "delivery_pct"} <= set(d.columns):
        return {}
    d["symbol"] = d["symbol"].astype(str).str.strip().str.upper()
    d["delivery_pct"] = pd.to_numeric(d["delivery_pct"].astype(str).str.strip(), errors="coerce")
    d = d[(d["delivery_pct"] > 0) & (d["delivery_pct"] <= 100)]
    if "series" in d.columns:
        d = d.assign(_r=d["series"].astype(str).str.strip().str.upper().map(_SERIES_RANK).fillna(9))
        d = d.sort_values("_r", kind="stable")
    d = d.drop_duplicates("symbol")
    return dict(zip(d["symbol"], d["delivery_pct"].astype(float)))


def store_delivery(conn, date_iso: str, values: dict) -> int:
    """Writes NSE rows only; returns how many bars got a value."""
    cur = conn.executemany(
        "UPDATE daily_prices SET delivery_pct=? WHERE symbol=? AND date=? AND exchange='NSE'",
        [(v, s, date_iso) for s, v in values.items()])
    conn.commit()
    return max(cur.rowcount, 0)


def missing_days(conn) -> list[str]:
    """Stored NSE days without delivery history, newest first."""
    return [r[0] for r in conn.execute(
        "SELECT date FROM daily_prices WHERE exchange='NSE' GROUP BY date "
        "HAVING AVG(CASE WHEN delivery_pct > 0 THEN 1.0 ELSE 0 END) < ? ORDER BY date DESC",
        (MIN_DAY_SHARE,))]


def _download(day: str):
    from datetime import date
    from ingestion.harvester import download_nse_delivery
    return download_nse_delivery(date.fromisoformat(day), retries=1)


def refill_delivery(conn, download=_download, max_seconds: float = 480, max_misses: int = 8,
                    pause: float = 0.3) -> dict:
    """Stops after `max_misses` failures in a row or `max_seconds`; the rest
    waits for the next run."""
    days, done, bars, misses, t0 = missing_days(conn), 0, 0, 0, time.monotonic()
    for day in days:
        if misses >= max_misses or time.monotonic() - t0 > max_seconds:
            break
        try:
            values = delivery_map(download(str(day)[:10]))
        except Exception:
            values = {}
        n = store_delivery(conn, day, values) if values else 0
        misses = 0 if n else misses + 1
        done, bars = done + (n > 0), bars + n
        time.sleep(pause)
    left = len(missing_days(conn)) if days else 0
    if days:
        print(f"   📦 Delivery history: {done} of {len(days)} missing day(s) filled "
              f"({bars:,} bars) · {left} left for the next run")
    return {"missing": len(days), "filled": done, "bars": bars, "left": left}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="market_data.db")
    ap.add_argument("--max-seconds", type=float, default=900)
    a = ap.parse_args()
    _c = sqlite3.connect(a.db)
    try:
        refill_delivery(_c, max_seconds=a.max_seconds)
    finally:
        _c.close()
