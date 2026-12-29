"""NSE's daily report bundle: corporate actions and board meetings (v17.25).

nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR<DDMMYY>.zip — same
host as the bhavcopy, so it also answers GitHub's runners (NSE's website API and
BSE's do not). Two of its files are read:

  bc…csv  SERIES,SYMBOL,…,RECORD_DT,…,EX_DT,…,PURPOSE  splits, bonuses, demergers,
          announced one to two weeks before the ex-date
  bm…txt  COMPANY SYMBOL : BM DATE : BM PURPOSE        board meetings, with the
          results date

Each file lists what is ahead on its own day, so every trading day is read once
(nse_report_days) and the entries accumulate. last_seen tells a valid entry from
one that was moved: AJMERA's split stood at 15-Jan-2026 until NSE put it on the 14th.
"""
from __future__ import annotations

import csv
import io
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

URL = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{:%d%m%y}.zip"
SHARE_SERIES = {"EQ", "BE", "BZ", "SM", "ST"}
MAX_SECONDS = 420          # per run; the rest is read in the next one
WORKERS = 4

_DDL = (
    "CREATE TABLE IF NOT EXISTS nse_report_days (day TEXT PRIMARY KEY, actions INTEGER, meetings INTEGER)",
    "CREATE TABLE IF NOT EXISTS nse_corporate_actions (symbol TEXT, ex_date TEXT, purpose TEXT, first_seen TEXT, "
    "last_seen TEXT, PRIMARY KEY (symbol, ex_date, purpose))",
    "CREATE TABLE IF NOT EXISTS nse_board_meetings (symbol TEXT, meeting_date TEXT, results INTEGER, purpose TEXT, "
    "first_seen TEXT, PRIMARY KEY (symbol, meeting_date))",
)


def _iso(x) -> str:
    s = str(x or "").strip()
    for f in ("%Y-%m-%d", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, f).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def parse_actions(text: str) -> list[tuple[str, str, str]]:
    """[(symbol, ex-date, purpose)] of the share series; ex-date or, if blank, record date."""
    rows = csv.DictReader(io.StringIO(text))
    if not rows.fieldnames or not {"SERIES", "SYMBOL", "EX_DT", "PURPOSE"} <= {str(f).strip() for f in rows.fieldnames}:
        raise ValueError("not NSE's corporate-action file")
    out = set()
    for r in rows:
        r = {str(k).strip(): str(v or "").strip() for k, v in r.items() if k}
        ex = _iso(r.get("EX_DT")) or _iso(r.get("RECORD_DT"))
        if r.get("SERIES") in SHARE_SERIES and r.get("SYMBOL") and ex:
            out.add((r["SYMBOL"], ex, " ".join(r.get("PURPOSE", "").upper().split())))
    return sorted(out)


_BM = re.compile(r"^(?P<head>.+?)\s+:\s+(?P<day>\d{1,2}-[A-Za-z]{3}-\d{4})\s+:\s*(?P<why>.*)$")


def parse_meetings(text: str) -> list[tuple[str, str, int, str]]:
    """[(symbol, meeting date, 1 = results are on the agenda, purpose)]. Purposes
    may run on over further lines; those lines carry no date and are skipped."""
    if "BM DATE" not in text[:300].upper():
        raise ValueError("not NSE's board-meeting file")
    out = {}
    for line in text.splitlines()[1:]:
        m = _BM.match(line.strip())
        if not m:
            continue
        sym, day = m["head"].split()[-1], _iso(m["day"].title())
        # "Financial Results/Dividend To consider …": the agenda comes before "To consider".
        agenda = re.split(r"\s(?:To|to)\s", m["why"], maxsplit=1)[0]
        res = int(bool(re.search(r"\bresults?\b", agenda, re.I)))
        if day and (sym, day) not in out or res:
            out[(sym, day)] = (sym, day, res, m["why"][:120])
    return sorted(out.values())


def fetch_day(day: date, session=None):
    """(actions, meetings) of one day; None = no answer; ([], []) = no file that day."""
    import requests
    from ingestion.harvester import NSE_HEADERS
    get = (session or requests).get
    for attempt in range(3):
        try:
            r = get(URL.format(day), headers=NSE_HEADERS, timeout=25)
            if r.status_code == 404:
                return [], []
            if r.status_code == 200:
                acts = meets = None
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    for n in z.namelist():
                        # The day in the name must be the day asked for.
                        m = re.fullmatch(r"(bc|bm)(\d{2})(\d{2})(?:20)?(\d{2})\.(?:csv|txt)", n.lower().split("/")[-1])
                        if not m or (m[2], m[3], m[4]) != tuple(f"{day:%d %m %y}".split()):
                            continue
                        text = z.read(n).decode("cp1252", errors="replace")
                        if m[1] == "bc":
                            acts = parse_actions(text)
                        else:
                            meets = parse_meetings(text)
                return None if acts is None else (acts, meets or [])
        except Exception:
            pass
        time.sleep(1 + attempt)
    return None


def ensure_tables(conn) -> None:
    for d in _DDL:
        conn.execute(d)


def refresh(conn, fetch=fetch_day, max_seconds: float = MAX_SECONDS) -> dict:
    """Read the bundle of every stored trading day not read yet, newest first."""
    ensure_tables(conn)
    have = {r[0] for r in conn.execute("SELECT day FROM nse_report_days")}
    days = [r[0] for r in conn.execute("SELECT DISTINCT date FROM daily_prices WHERE exchange='NSE' ORDER BY date DESC")]
    todo = [d for d in days if d not in have]
    t0, ok, failed = time.time(), 0, []
    with ThreadPoolExecutor(WORKERS) as pool:
        for k in range(0, len(todo), WORKERS * 2):
            if time.time() - t0 > max_seconds:
                break
            chunk = todo[k:k + WORKERS * 2]
            for d, got in zip(chunk, pool.map(lambda x: fetch(date.fromisoformat(x)), chunk)):
                if got is None:
                    failed.append(d)
                    continue
                acts, meets = got
                conn.executemany("INSERT INTO nse_corporate_actions VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                                 "first_seen=min(first_seen, excluded.first_seen), last_seen=max(last_seen, excluded.last_seen)",
                                 [(*a, d, d) for a in acts])
                conn.executemany("INSERT INTO nse_board_meetings VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                                 "results=max(results, excluded.results), first_seen=min(first_seen, excluded.first_seen)",
                                 [(*m, d) for m in meets])
                if acts or meets or d < days[0]:      # today's file may still be missing: ask again
                    conn.execute("INSERT OR REPLACE INTO nse_report_days VALUES (?,?,?)", (d, len(acts), len(meets)))
                    ok += 1
            conn.commit()
            if len(failed) >= WORKERS * 2 and not ok:
                break                                 # the host does not answer today
    left = len(todo) - ok
    return {"read": ok, "left": left, "failed": failed, "seconds": round(time.time() - t0)}
