"""
ai/llm_errors.py — v17.24.1 · LLM errors that fail every call the same way

On 29-Dec-2026 the LLM key's spend budget was used up (HTTP 402). The run sent
107 news requests and 8 card requests that could not succeed, and the dashboard
showed NEUTRAL / NONE / NO in the news columns as if the news had been read.
"""
from __future__ import annotations

import re


def stop_reason(err) -> str:
    """Short plain reason when no further LLM call can succeed in this run
    (budget used up, key refused), else ''. Rate limits (429), timeouts and
    server errors return '': the next call may work."""
    s = str(err or "")
    low = s.lower()
    m = re.search(r"\bhttp (\d{3})\b", low)
    code = m.group(1) if m else ""
    if code == "402" or "budget exceeded" in low or "insufficient_quota" in low:
        return "LLM spend budget used up" + (f" (HTTP {code})" if code else "")
    if code == "401":
        return "LLM key refused (HTTP 401)"
    return ""


def missing_ai_note(stocks, cards) -> str:
    """One line for the dashboard and the e-mail when AI content is missing
    because LLM calls failed; '' on a normal run. `cards` = {symbol: text}."""
    det = [(s.get("news_detail") or {}) for s in (stocks or [])]
    unread = [d for d in det if d.get("news_unread")]
    asked = [d for d in det if d.get("news_headline_count")]
    failed = [str(t) for t in (cards or {}).values()
              if str(t).startswith("[AI") and "verdict AVOID" not in str(t)]
    parts = []
    if unread:
        parts.append(f"news not read for {len(unread)} of {len(asked)} stocks with headlines")
    if failed:
        parts.append(f"{len(failed)} of {len(cards)} AI notes missing")
    if not parts:
        return ""
    why = next((r for r in map(stop_reason, [d.get("news_raw_llm") or d.get("news_reason") for d in unread]
                               + failed) if r), "LLM calls failed")
    return f"AI part incomplete today: {why} — " + ", ".join(parts) + ". All other figures are complete."
