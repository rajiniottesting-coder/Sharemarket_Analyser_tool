"""
fetch_nse_local.py  —  v17.13
=================================
Runs on YOUR machine (a residential IP that NSE serves), NOT on GitHub
Actions. Fetches the two datasets NSE refuses to give a datacenter IP:

    1. Bulk promoter-pledge %  (pledge_pct)
    2. Shareholding pattern    (promoter / FII / DII %)

and writes them to a single committed snapshot:

    data/nse_snapshot.json

which the pipeline reads as a FALLBACK when its own live NSE call returns
nothing (which is every run on Actions). The pipeline validates the file
(schema + freshness) before using a single number — see
ingestion/nse_snapshot.py.

WHY A FILE, NOT THE DB
market_data.db exists only as a GitHub Actions artifact; this machine cannot
write into it. A small committed JSON is the one channel that flows from
your residential IP into the runner.

HOW TO RUN (v17.23.1: by hand, there is no scheduled task any more)
Double-click fetch_nse_now.bat on any weekday. It runs
    python fetch_nse_local.py --push --interactive
The pipeline uses a snapshot for 14 days, so about once a week is enough
(these figures change quarterly). Avoid Sundays: NSE's pledge list came back
empty on every Sunday fetch checked; such a run keeps the previous file and
exits 3 (v17.20.1).

REUSE, NOT REIMPLEMENTATION
Parsing is delegated to the pipeline's own functions
(backfill_history._nse_shareholding, ingestion.nse_pledge.fetch_bulk_pledge_data)
so the numbers here are byte-identical to what the pipeline would have
produced had NSE not blocked it. No second parser to drift.

SAFETY
  · Never writes a snapshot with zero usable records — an empty file would
    be "valid" and silently blank every stock. Keeps the previous snapshot.
  · v17.20.1: never lets a PARTIAL fetch wipe a section either. If pledge (or
    shareholding) comes back empty while the previous snapshot is still
    usable and has rows for it, the previous file is kept untouched (exit 3).
    It keeps its own fetched_at, so it still expires after 14 days.
  · --push only commits when the file actually changed.
  · Any failure leaves the previous snapshot untouched.
  · --push alone never opens a sign-in window (v17.13.5). --interactive
    (v17.23.1) is for a run with a person at the keyboard: if the quiet push
    fails, it pushes once more with the GitHub sign-in allowed.
"""

import os
import sys
import json
import argparse
import datetime as _dt
import subprocess

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

SNAPSHOT_PATH = os.path.join(_HERE, "data", "nse_snapshot.json")
SNAPSHOT_VERSION = 1
PIPELINE_BRANCH = "main"      # the branch the daily pipeline checks out


def _universe_symbols(with_names: bool = False):
    """Symbols to fetch shareholding for.

    v17.13.1: the laptop has NO market_data.db (it lives only on Actions), so
    the previous DB-first lookup returned nothing and the fetcher iterated
    zero symbols. Order now:
      1. data/nse_symbols.txt  — a committed list you control (one per line).
         The pipeline's last top-100 is a good source; see README.
      2. NSE's own NIFTY 500 constituent CSV (public, no auth) — covers every
         Gold candidate the funnel could ever produce.
      3. Fallback: whatever symbols the pledge report itself returned.
    """
    syms = []
    # 1. committed list
    try:
        lst = os.path.join(_HERE, "data", "nse_symbols.txt")
        if os.path.exists(lst):
            with open(lst, encoding="utf-8") as fh:
                syms = [ln.strip().upper() for ln in fh if ln.strip() and not ln.startswith("#")]
            if syms:
                print(f"   universe: {len(syms)} symbols from data/nse_symbols.txt")
                return (sorted(set(syms)), {}) if with_names else sorted(set(syms))
    except Exception:
        pass
    # 2. NIFTY 500 from NSE archives (plain CSV, no bot wall)
    try:
        import csv, io, requests
        r = requests.get("https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
                         timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200 and r.text:
            name_map = {}
            for row in csv.DictReader(io.StringIO(r.text)):
                sy = (row.get("Symbol") or "").strip().upper()
                nm = (row.get("Company Name") or "").strip()
                if sy:
                    syms.append(sy)
                    if nm:
                        from ingestion.nse_pledge import _norm_name
                        name_map[_norm_name(nm)] = sy
            if syms:
                print(f"   universe: {len(syms)} symbols from NSE NIFTY 500 list "
                      f"({len(name_map)} name->symbol pairs)")
                return (sorted(set(syms)), name_map) if with_names else sorted(set(syms))
    except Exception as e:
        print(f"   ⚠️  NIFTY 500 list fetch failed: {e}")
    return (sorted(set(syms)), {}) if with_names else sorted(set(syms))


def _import_pipeline_parsers():
    """backfill_history reads sys.argv[1] at import time (as a day count), so
    our own CLI flags would crash it. Import with a clean argv, then restore."""
    saved = sys.argv
    sys.argv = [saved[0]]
    try:
        from backfill_history import _nse_session, _nse_shareholding
        from ingestion.nse_pledge import fetch_bulk_pledge_data
    finally:
        sys.argv = saved
    return _nse_session, _nse_shareholding, fetch_bulk_pledge_data


def fetch_snapshot() -> dict:
    _nse_session, _nse_shareholding, fetch_bulk_pledge_data = _import_pipeline_parsers()

    session = _nse_session()

    # ── 0. Symbol universe + company-name -> symbol map (NIFTY 500 CSV) ──
    # v17.13.3: NSE's pledge payload carries comName only, no symbol. The
    # NIFTY 500 CSV has both columns, so it doubles as the name map.
    syms, name_map = _universe_symbols(with_names=True)

    # ── 1. Bulk pledge (one call, whole market) ──
    print("📥 NSE bulk pledge …")
    pledge = {}
    try:
        pledge = fetch_bulk_pledge_data(session, name_map=name_map) or {}
    except Exception as e:
        print(f"   ⚠️  pledge fetch failed: {e}")
    print(f"   pledge records: {len(pledge)}")

    # ── 2. Shareholding per symbol (promoter; FII/DII not exposed by NSE) ──
    syms = syms or sorted(pledge.keys())
    print(f"📥 NSE shareholding for {len(syms)} symbols …")
    share = {}
    for i, sym in enumerate(syms, 1):
        try:
            rec = _nse_shareholding(sym, session) or {}
            # v17.26: a promoter holding of 0 is kept when the public holds (nearly)
            # everything (ITC, HDFC Bank, L&T); 0 next to anything else is a gap.
            if not rec.get("promoter_pct") and float(rec.get("public_float") or 0) < 95:
                rec.pop("public_float", None)
            if rec and any(float(rec.get(k, 0) or 0) > 0
                           for k in ("promoter_pct", "public_float", "fii_pct", "dii_pct")):
                share[sym] = {k: round(float(rec.get(k, 0) or 0), 2)
                              for k in ("promoter_pct", "fii_pct", "dii_pct")}
                # v17.24: the change between two consecutive filings, with
                # their dates, so the pipeline never has to compare sources.
                for k in ("promoter_qoq", "as_on", "prior_as_on"):
                    if k in rec:
                        share[sym][k] = rec[k]
        except Exception:
            pass
        if i % 25 == 0:
            print(f"   … {i}/{len(syms)}  ({len(share)} with data)")
    print(f"   shareholding records: {len(share)}")
    print(f"   promoter change against the previous quarter: "
          f"{sum('promoter_qoq' in r for r in share.values())}")

    return {
        "version": SNAPSHOT_VERSION,
        "fetched_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": "fetch_nse_local.py (residential IP)",
        "pledge": {k: round(float(v), 2) for k, v in pledge.items()},
        "shareholding": share,
    }


def _load_existing() -> dict:
    try:
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _load_usable_previous() -> dict:
    """v17.20.1: the previous snapshot if the PIPELINE would still use it,
    else {}. Uses the pipeline's own rule (ingestion.nse_snapshot.load_snapshot:
    valid schema, some records, fetched_at <= 14 days old) so the fetcher and
    the pipeline can never disagree about what "still usable" means. Its
    one-line log is suppressed here; it describes the pipeline's view."""
    try:
        import io
        import contextlib
        from ingestion.nse_snapshot import load_snapshot
        with contextlib.redirect_stdout(io.StringIO()):
            return load_snapshot(SNAPSHOT_PATH, quiet=True) or {}
    except Exception:
        return {}


def _sections_lost(new_snap: dict, prev_usable: dict) -> list:
    """Sections this fetch returned EMPTY that the usable previous snapshot
    still has rows for. Writing the new file would wipe them."""
    return [name for name in ("pledge", "shareholding")
            if not (new_snap.get(name) or {}) and (prev_usable.get(name) or {})]


def _probe() -> int:
    """Diagnostic only. Shows, per endpoint, the exact HTTP status and the
    first 160 bytes of the body — so 403 (blocked) vs 404 (moved) vs 200-but-
    HTML (bot challenge page) vs 200-JSON (works) is settled in one look."""
    _nse_session, _, _ = _import_pipeline_parsers()
    import requests
    sess = _nse_session()
    hdrs = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-pledged-data",
            "X-Requested-With": "XMLHttpRequest"}
    print(f"🔎 cookies after warm-up: {list(sess.cookies.keys()) or 'NONE (warm-up blocked?)'}")
    for url in ("https://www.nseindia.com/api/corporate-pledgedata",
                # shareholding candidates — corp-info is 404 now; probe the likely successors
                "https://www.nseindia.com/api/corp-info?symbol=RELIANCE",
                "https://www.nseindia.com/api/corporate-share-holdings-master?index=equities&symbol=RELIANCE",
                "https://www.nseindia.com/api/quote-equity?symbol=RELIANCE&section=trade_info",
                "https://www.nseindia.com/api/top-corp-info?symbol=RELIANCE&market=equities",
                "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"):
        try:
            r = sess.get(url, timeout=20, headers=hdrs)
            body = (r.text or "")[:160].replace("\n", " ")
            kind = ("JSON" if body.lstrip().startswith(("{", "[")) else
                    "HTML/challenge" if "<html" in body.lower() else "other")
            print(f"  HTTP {r.status_code:<4} {kind:<14} {url}\n        {body!r}")
            # v17.13.2: for the endpoint that WORKS, dump its structure so the
            # parser is written from the real schema, not a guess.
            if r.status_code == 200 and kind == "JSON":
                try:
                    j = r.json()
                    if isinstance(j, dict):
                        print(f"        top-level keys: {sorted(j.keys())}")
                        for k, v in j.items():
                            if isinstance(v, list) and v:
                                first = v[0]
                                print(f"        '{k}': list of {len(v)}; first item type={type(first).__name__}")
                                if isinstance(first, dict):
                                    print(f"           fields: {sorted(first.keys())}")
                                    print(f"           sample: { {kk: first[kk] for kk in list(first)[:6]} }")
                                else:
                                    print(f"           sample: {v[:3]!r}")
                    elif isinstance(j, list) and j:
                        print(f"        top-level: list of {len(j)}; first fields: {sorted(j[0].keys()) if isinstance(j[0],dict) else type(j[0]).__name__}")
                        # v17.13.3: shareholding-master — the % values are NOT top-level.
                        # Open the fields that plausibly hold them.
                        if isinstance(j[0], dict):
                            f0 = j[0]
                            for k in ("pr_and_prgrp", "public_val", "employeeTrusts", "underlyingDrs", "date", "symbol"):
                                if k in f0:
                                    print(f"           {k} = {f0[k]!r}"[:300])
                    # top-corp-info: open shareholdings_patterns fully
                    if isinstance(j, dict) and "shareholdings_patterns" in j:
                        sp = j["shareholdings_patterns"]
                        print(f"        shareholdings_patterns type={type(sp).__name__}")
                        if isinstance(sp, dict):
                            print(f"           keys: {sorted(sp.keys())}")
                            d = sp.get("data")
                            if isinstance(d, dict):
                                for dk, dv in list(d.items())[:3]:
                                    print(f"           data['{dk}'] = {dv!r}"[:400])
                            elif isinstance(d, list) and d:
                                print(f"           data: list of {len(d)}; first = {d[0]!r}"[:400])
                        else:
                            print(f"           value: {sp!r}"[:400])
                except Exception as e:
                    print(f"        (could not introspect: {e})")
        except Exception as e:
            print(f"  ERR  {url}\n        {e}")
    print("\nReading: 200+JSON = works · 403 = blocked for this client · 404 = path moved · "
          "200+HTML = bot challenge (cookie/fingerprint) · warm-up NONE = homepage itself blocked")
    return 0


def _git(*args, **kw):
    # v17.13.5: GIT_TERMINAL_PROMPT=0 + GCM_INTERACTIVE=Never stop git /
    # Credential Manager from opening a "Sign in to GitHub" window that an
    # unattended run can never answer: the push fails fast with a clear
    # message instead of hanging behind a popup.
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never",
               GCM_PROMPT="false")
    return subprocess.run(["git", "-C", _HERE, *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=env, **kw)


def _git_out(r) -> str:
    return ((r.stdout or "") + (r.stderr or "")).strip()


def _push_with_sign_in() -> int:
    """v17.23.1: push with a person at the keyboard. Nothing is captured and
    no prompt is disabled, so a sign-in window can open and be answered."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE", "GCM_PROMPT")}
    return subprocess.run(["git", "-C", _HERE, "push"], env=env).returncode


def _wrong_branch() -> str:
    """Name of the checked-out branch when it is not the pipeline's, else ''."""
    r = _git("rev-parse", "--abbrev-ref", "HEAD")
    name = (r.stdout or "").strip()
    return "" if r.returncode != 0 or name == PIPELINE_BRANCH else name


def _push_snapshot(snap, interactive: bool = False) -> int:
    """Commit the snapshot, rebase onto the remote, push. 0 = it is on GitHub."""
    n_pl, n_sh = len(snap["pledge"]), len(snap["shareholding"])
    rel = os.path.relpath(SNAPSHOT_PATH, _HERE).replace("\\", "/")
    # 1. Stage and commit ONLY the snapshot (the pathspec keeps anything else
    #    the owner has staged out of this commit), BEFORE the rebase: the
    #    other order failed with "cannot pull with rebase: unstaged changes".
    r = _git("add", "--", rel)
    if r.returncode == 0:
        r = _git("commit", "-m", f"chore(nse-snapshot): pledge {n_pl} / shareholding {n_sh} "
                                 f"@ {snap['fetched_at'][:10]}", "--", rel)
    if r.returncode != 0:
        if "nothing to commit" in _git_out(r) or "no changes added" in _git_out(r):
            print("ℹ️  snapshot unchanged — nothing new to commit")
        else:
            print(f"⚠️  git commit failed:\n{_git_out(r)}")
            return 1
    # 2. Rebase onto the remote (dodges the keep-alive bot); other unstaged
    #    edits are left alone via --autostash. On a conflict, undo the rebase
    #    so the checkout is usable and the next run can start clean.
    r = _git("pull", "--rebase", "--autostash", "--quiet")
    if r.returncode != 0:
        _git("rebase", "--abort")
        print(f"⚠️  git pull --rebase failed (the fetched data is safe on this "
              f"computer, not on GitHub):\n{_git_out(r)}")
        return 1
    # 3. Push quietly; with a person present, once more with sign-in allowed.
    r = _git("push")
    if r.returncode != 0:
        out = _git_out(r)
        print(f"⚠️  git push failed (the fetched data is safe on this computer, "
              f"not on GitHub):\n{out}")
        if not interactive:
            if any(k in out.lower() for k in ("authentication", "could not read username",
                                              "terminal prompts disabled", "403", "permission")):
                print("   GitHub sign-in is not saved for unattended use. "
                      "Double-click fetch_nse_now.bat and sign in once.")
            return 1
        print("\n🔑 Trying once more. If a GitHub sign-in window opens, sign in there.")
        if _push_with_sign_in() != 0:
            print("⚠️  the upload failed again — send a screenshot of this window.")
            return 1
    print("🚀 pushed")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true",
                    help="git add/commit/push the snapshot if it changed")
    ap.add_argument("--interactive", action="store_true",
                    help="with --push: a person is at the keyboard, so a failed push is "
                         "tried once more with the GitHub sign-in window allowed")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and report, but do not write the file")
    ap.add_argument("--probe", action="store_true",
                    help="diagnostic: print raw HTTP status + first bytes from each "
                         "NSE endpoint so a block vs a moved path is unambiguous")
    args = ap.parse_args()

    if args.probe:
        return _probe()

    if args.push and not args.dry_run:
        # Before the 4-minute fetch: a push from another branch would succeed
        # but never reach the pipeline.
        other = _wrong_branch()
        if other:
            print(f"❌ This folder is on branch '{other}', but the pipeline reads "
                  f"'{PIPELINE_BRANCH}'. Run  git checkout {PIPELINE_BRANCH}  and start again.")
            return 1

    snap = fetch_snapshot()
    n_pl, n_sh = len(snap["pledge"]), len(snap["shareholding"])

    if n_pl == 0 and n_sh == 0:
        print("❌ No usable records from NSE — snapshot NOT written "
              "(previous snapshot kept). Are you on a residential IP?")
        return 2

    # v17.20.1: a PARTIAL fetch must not wipe a section the previous snapshot
    # still holds. On 27-Sep and 11-Oct-2026 (both Sundays) NSE returned an
    # empty pledge list while shareholding worked; writing that file replaced
    # ~340 good pledge rows with {} and blanked Pledge % for a week. If the
    # previous snapshot is still usable and has rows for a section this fetch
    # came back empty for, keep the previous file untouched. It keeps its own
    # fetched_at, so it still expires on schedule - nothing old is re-dated.
    # If the previous file is stale or missing, the partial snapshot is
    # written as before (fresh data for one section beats none).
    prev_usable = _load_usable_previous()
    lost = _sections_lost(snap, prev_usable)
    if lost:
        print(f"⚠️  NSE returned no {' / '.join(lost)} records this run "
              f"(pledge {n_pl}, shareholding {n_sh}) — snapshot NOT written; "
              f"previous snapshot from {prev_usable.get('fetched_at')} kept "
              f"(pledge {len(prev_usable.get('pledge') or {})}, shareholding "
              f"{len(prev_usable.get('shareholding') or {})}). Run again later — "
              f"NSE's pledge list has come back empty on Sundays.")
        return 3

    if args.dry_run:
        print(f"✅ dry-run: would write {n_pl} pledge + {n_sh} shareholding records")
        return 0

    prev = _load_existing()
    changed = (prev.get("pledge") != snap["pledge"]
               or prev.get("shareholding") != snap["shareholding"])

    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    with open(SNAPSHOT_PATH, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=1, sort_keys=True)
    print(f"✅ wrote {os.path.relpath(SNAPSHOT_PATH, _HERE)}: "
          f"{n_pl} pledge + {n_sh} shareholding · fetched_at {snap['fetched_at']}")

    if args.push:
        rc = _push_snapshot(snap, interactive=args.interactive)
        if rc != 0:
            return rc
    from ingestion.nse_snapshot import MAX_AGE_DAYS as _keep
    last = _dt.datetime.fromisoformat(snap["fetched_at"]) + _dt.timedelta(days=_keep)
    if n_pl == 0 or n_sh == 0:
        print(f"⚠️  NSE returned no {'pledge' if n_pl == 0 else 'shareholding'} records "
              f"this time, so that data stays blank. Run again on another weekday.")
    print(f"📅 The pipeline can use this data until {last:%a %d-%b-%Y}. "
          f"Run again on a weekday before then.")
    return 0


if __name__ == "__main__":
    sys.exit(main())