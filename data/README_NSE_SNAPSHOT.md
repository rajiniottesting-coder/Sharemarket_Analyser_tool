# NSE pledge / DII snapshot — local fetch setup

NSE serves your home/office IP but blocks GitHub's datacenter runners, so
pledge % and promoter % cannot be fetched on Actions. `fetch_nse_local.py` runs on
**your laptop** (by hand, on a weekday), writes `data/nse_snapshot.json`, and pushes it. The
pipeline validates the file (schema + ≤ 14 days old) and uses it to fill
blanks. Promoter % is the exception: the company's NSE filing replaces Yahoo's
estimate (v17.24). It never raises.

## One-time setup

1. **Verify by hand first** (from the repo root, on your normal broadband — not
   a VPN):
   ```
   python fetch_nse_local.py --dry-run
   ```
   You should see non-zero counts (typically `pledge records: ~340` and
   `shareholding records: ~470` for the NIFTY 500 universe). Zeros mean NSE
   is not serving you right now — retry later.

2. **First real run:**
   ```
   python fetch_nse_local.py --push --interactive
   ```
   Writes the file, commits it as
   `chore(nse-snapshot): pledge N / shareholding M @ YYYY-MM-DD`, and pushes.

3. **Confirm on Actions** — trigger the pipeline; the log should show
   ```
   ✅ NSE snapshot: N pledge + M shareholding records, Xd old (≤ 14d) — used as fallback for blanks
   📌 NSE snapshot applied to blanks: pledge N · DII N · ...
   ```

## Refresh it: double-click `fetch_nse_now.bat`

There is **no scheduled task** (owner decision, 28-Dec-2026). Run it by hand
**on any weekday, about once a week**:

1. Double-click `fetch_nse_now.bat` in the repo root. It takes about 5 minutes.
2. If a GitHub sign-in window opens, sign in there.
3. Wait for **DONE** or **NOT DONE**. On success the window also shows the last
   day the pipeline can use the data.

- **Limit:** the pipeline ignores a snapshot older than **14 days**; Pledge %
  then shows `—` until the next good fetch. Pledge changes quarterly, so
  running it more than once a week adds nothing.
- **Not on Sundays:** NSE's pledge list came back empty on every Sunday fetch
  checked. Such a run keeps the previous file and exits 3 (v17.20.1).
- **Same thing from a terminal:** `python fetch_nse_local.py --push --interactive`

To remove the old scheduled task, in Command Prompt:
`schtasks /delete /tn "NSE snapshot fetch"`

## What NSE does and does not provide (verified 18-Sep-2026)

| Field | Source | Status |
|---|---|---|
| Pledge % | `corporate-pledgedata` → `percSharesPledged` | ✅ live |
| Promoter % | `corporate-share-holdings-master` → `pr_and_prgrp` | ✅ live |
| Promoter change vs the previous quarter | same → two filings 80–100 days apart, matched by date (v17.24) | ✅ live; snapshots fetched before v17.24 do not have it, so run the fetch once after updating |
| Public % | same → `public_val` | ✅ live |
| **DII % / FII %** | — | ❌ **NSE's free API no longer exposes these separately**; the old `corp-info` endpoint that had `diisTotal`/`fiisTotal` is retired (404). DII stays `—`; the dashboard's FII % is yfinance's institutional holding (FII + DII combined), used as a proxy. Neither is derived from the public bucket — that would be a fabricated number. |

## Where you see it

- **Full Dashboard, row 2:** `Pledge/Promoter data as of DD-Mon-YYYY HH:MM IST (Nd old)`.
  More than 7 days old: run `fetch_nse_now.bat` in the next few days.
- **Pledge Direction** compares today's pledge with the value stored 80–130 days
  ago (real history from 17-Sep-2026). Until v17.24 every such stock read FALLING.

## What the file is

One file, **overwritten** on every fetch — it never accumulates. Old
snapshots survive only in git history (~50 KB each), which doubles as an
audit trail of how each stock's pledge/DII moved.

## Troubleshooting

| Log line on Actions | Meaning | Do |
|---|---|---|
| `NSE snapshot: … not present` | file never pushed | run step 2 |
| `… Xd old (> 14d) — ignored as stale` | no fetch for 2+ weeks | double-click `fetch_nse_now.bat` |
| `… missing keys` / `unreadable` | file corrupted | re-run the fetch; it overwrites |
| fetcher prints `No usable records` | NSE blocked *your* IP this moment | VPN off? retry in a few min |
| window: `git push failed`, then `Trying once more` | the saved GitHub sign-in did not work | sign in when the window opens; if it ends NOT DONE, the data is safe on the laptop and goes up with the next run that works |
| window: `This folder is on branch …` | another branch is checked out; the pipeline reads `main` | `git checkout main`, then run it again |
| fetcher: `git pull --rebase failed` | a real conflict with the remote | the rebase is undone and the data is safe on the laptop (v17.23.1); send the message to whoever maintains the repo |
| fetcher prints `NSE returned no pledge records this run … kept` (exit 3) | NSE answered one call (usually pledge, on Sundays) with an empty list; the previous snapshot is kept untouched (v17.20.1) | nothing breaks — double-click `fetch_nse_now.bat` on a weekday; the kept file still expires 14 days after its own fetch |
| commit message reads `pledge 0 / …` | an empty pledge list **and** the previous snapshot was already stale or missing, so the fresh shareholding was written alone | double-click `fetch_nse_now.bat` later; pledge shows `—` until a good fetch |

How the upload works: it commits **only** the snapshot, then runs
`git pull --rebase --autostash` (so the keep-alive bot's commits are picked up
and your other uncommitted edits are left alone), then pushes with sign-in
windows disabled (v17.13.5). With `--interactive`, which the bat uses, a failed
push is tried once more with the sign-in window allowed (v17.23.1).
