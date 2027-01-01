# -*- coding: utf-8 -*-
"""
reporting/tooltip_formatter.py
────────────────────────────────────────────────────────────────────────────────
Centralised tooltip system for the NSE/BSE Analyser Excel dashboard.

Session 16 (final push): replaces the legacy "💡 short\\n\\nfull" comment style
with a polished, structured hover + visible ⓘ header cue + rich Tooltip
Reference sheet.

Public API:
    TIPS                            — dict[header_name] -> (short, full)
    format_tooltip(header, short, full) -> str
    apply_tooltips(ws, header_row, col_headers,
                   add_cue=True, ref_anchors=None) -> None
    build_reference_sheet(wb, after_sheet=None) -> dict[header -> row]

Design notes:
- Openpyxl writes only the legacy (VML) comment format, so we cannot style
  the hover box itself (yellow background, Tahoma font, callout arrow are
  drawn by Excel). Everything we CAN control — text layout, icons, box
  dimensions — is polished here.
- The visible ⓘ cue on the header tells users a tooltip exists without
  requiring them to hover blindly.
- The Tooltip Reference sheet is the main "modern" visual upgrade — full
  colour, borders, typography — linked from every header via hyperlink.
"""

from __future__ import annotations
from typing import Dict, Iterable, Optional, Tuple

from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# ════════════════════════════════════════════════════════════════════════════
# TIP DATA — single source of truth for every column explanation
# ════════════════════════════════════════════════════════════════════════════
TIPS: Dict[str, Tuple[str, str]] = {
    # ── Identity & classification ───────────────────────────────────────────
    "Symbol": ("Stock ticker / trading symbol", "NSE or BSE code used for placing orders."),
    "Company Name": ("Full legal entity name", "Registered company name on the exchange."),
    "Company": ("Full company name", "Legal registered company name."),
    "Sector": ("Industry classification",
               "Used for rotation analysis and peer comparison.\n"
               "Stage 2 sectors offer the best entry opportunities."),
    "Exchange": ("DUAL_LISTED = best liquidity",
                 "DUAL_LISTED: Both NSE + BSE (best liquidity).\n"
                 "NSE_ONLY: Good liquidity. BSE_ONLY: lower, check volume.\n"
                 "BSE_SME: very low liquidity — high impact cost.\n"
                 "When BSE bhavcopy unavailable, an allowlist of dual-listed\n"
                 "Nifty-100 + popular mid-caps tags DUAL_LISTED."),
    "Cap Category": ("LARGE=safest · MICRO=speculative",
                     "BUY cutoffs: LARGE≥60, MID≥63, SMALL≥66, MICRO≥70.\n"
                     "LARGE: >₹20,000Cr. MID: ₹5,000–20,000Cr.\n"
                     "SMALL: ₹500–5,000Cr. MICRO: <₹500Cr."),
    "BSE Code": ("6-digit BSE scrip code",
                 "Used on BSE terminal. NSE uses Symbol; BSE uses this numeric code.\n"
                 "Helpful when the same company has different tickers across exchanges."),

    # ── Verdicts & composite scores ─────────────────────────────────────────
    "Verdict": ("BUY · OVERVALUED · WATCHLIST · NEUTRAL · AVOID",
                "BUY: clears cap-tier threshold + MoS>−10%.\n"
                "OVERVALUED: clears threshold but MoS blocks (wait for pullback).\n"
                "WATCHLIST: in watch band below BUY threshold.\n"
                "NEUTRAL: above AVOID floor but below WATCHLIST min.\n"
                "AVOID: Score<38. Cutoffs: LARGE≥60, MID≥63, SMALL≥66, MICRO≥70.\n"
                "Tech Override: MoS relaxes to −20% if Score≥70+ST=BUY+Stage 2.\n"
                "Dots: how far the score is from the limit of its rating (●●● 5+\n"
                "points, ●●○ 2–5, ●○○ under 2). They are NOT a chance of success;\n"
                "how BUY ratings really did is on the 🔍 Rating Check sheet.\n"
                "v10.9: Score also carries a forensic quality adjustment\n"
                "from Altman Z / Earn Quality / ND-EBITDA / Int Coverage\n"
                "(max +8 / min −10) — see Score /100 tooltip for detail.\n"
                "v10.17: BUY requires ≥3 of 5 sub-score dimensions to be\n"
                "informed (real data fired). Otherwise demoted to\n"
                "WATCHLIST ●●● (thin data).\n"
                "v12.0: NEUTRAL stocks now appear in the Full Dashboard\n"
                "regardless of fundamentals. Stage 3 already enforces the\n"
                "quality gate; the prior 'exceptional NEUTRAL only' filter\n"
                "was removed because it silently shrank the dashboard\n"
                "below 100 rows whenever the AI quota was exhausted.\n"
                "v12.1: reconciler hotfix — Exchange tag is now derived\n"
                "purely from ISIN match (not symbol-match) for stocks with\n"
                "no ISIN, so non-equity tickers (indices, ETFs) no longer\n"
                "get falsely tagged DUAL_LISTED."),
    # v13.x: Quick Pick — archetype label assigned by
    # ScoringEngine._assign_quick_pick(). Distinct from Verdict (which is
    # cap-tier+MoS-gated). Possible values:
    #   DEEP VALUE EARLY MOVER · DEEP VALUE · EARLY MOVER · AVOID / EXIT · WATCHLIST
    # The 'label' field is already populated on every stock dict in
    # scoring_engine.calculate_composite_score() (line 324). Color styling
    # falls back to the existing VERDICT_STYLES map keys when the label
    # matches one of those entries.
    "Quick Pick": ("⭐ Archetype label — distinct from Verdict",
                   "Tags each stock by INVESTING ARCHETYPE. Distinct from Verdict:\n"
                   "  · Verdict asks 'should you act?' (cap-tier + MoS-gated)\n"
                   "  · Quick Pick asks 'what kind of signal is this?'\n"
                   "Verdict and Quick Pick CAN disagree — that's by design.\n"
                   "\n"
                   "How values are assigned (priority order, FIRST MATCH WINS):\n"
                   "\n"
                   "1. DEEP VALUE EARLY MOVER (gold) — 3 factors (combo)\n"
                   "    if MoS > 25% AND Score > 70 AND EarlyEntry ≥ 60\n"
                   "    → Top conviction: cheap + breakout signal firing.\n"
                   "\n"
                   "2. DEEP VALUE (green)\n"
                   "    elif MoS > 25% AND Score > 70\n"
                   "    → Cheap vs fair value, no breakout yet.\n"
                   "    Since v17.24 this label keeps a stock OUT of Gold: 42 closed\n"
                   "    picks won 29% and lost 14.8 R; the others won 67%. Still\n"
                   "    tracked for comparison (Performance sheet).\n"
                   "\n"
                   "3. EARLY MOVER (gold)\n"
                   "    elif EarlyEntry ≥ 70 AND Score > 55\n"
                   "    → Technical breakout firing, may not be deeply discounted.\n"
                   "\n"
                   "4. AVOID / EXIT (red)\n"
                   "    elif Score < 38 OR (Score < 45 AND MoS < −30%)\n"
                   "    → Weak fundamentals + bad value — stay out / exit.\n"
                   "\n"
                   "5. WATCHLIST (pale yellow)\n"
                   "    else → no special pattern. Shown as — next to another\n"
                   "    verdict, because BUY + WATCHLIST reads as a contradiction.\n"
                   "\n"
                   "Why does DEEP VALUE EARLY MOVER use 3 factors when others use 2?\n"
                   "It's not an 'extra factor' — it's the COMBO of the two\n"
                   "single-archetype rules above it. Inherits the value gates from\n"
                   "DEEP VALUE (MoS>25% AND Score>70) and adds a momentum check.\n"
                   "Note the EE threshold drops 70 → 60 in the combo: when value\n"
                   "and quality are both high, you don't need an extreme momentum\n"
                   "signal — moderate confirmation is enough. Pure EARLY MOVER\n"
                   "needs EE ≥ 70 because momentum is the ONLY thing speaking for\n"
                   "stocks that may not have great fundamentals (Score > 55 floor,\n"
                   "no MoS gate).\n"
                   "\n"
                   "Inputs read from each stock's composite-score dict:\n"
                   "  Score = composite_score (the 'Score /100' column)\n"
                   "  MoS = mos_pct (the 'MoS %' column)\n"
                   "  EarlyEntry = early_entry_score (the 'Early Entry /100' column)\n"
                   "\n"
                   "Use AutoFilter on this column to instantly isolate top picks.\n"
                   "Cell color is based on the LABEL itself (not the row's verdict),\n"
                   "so Quick Pick stands out even on rows where verdict is WATCHLIST.\n"
                   "\n"
                   "v13.x timing: Quick Pick is computed twice. First inside\n"
                   "ScoringEngine.calculate_composite_score() (the moment the\n"
                   "composite is finalised), then re-computed in master_funnel\n"
                   "AFTER the Score Convergence +8 EE bonus fires. The bonus\n"
                   "can flip EE across the 60 / 70 archetype thresholds, so the\n"
                   "second call ensures the displayed Quick Pick matches the EE\n"
                   "in the same row. Re-runs only when the bonus actually fires.\n"
                   "\n"
                   "Source: scoring_engine._assign_quick_pick() (L494-507)."),
    "Score /100": ("≥70 strong · ≥60 watch · <38 avoid",
                   "Weighted composite (0-100):\n"
                   "Fundamental 39% + Technical 33% + EarlyEntry 17%\n"
                   "+ Safety 11% ± Sentiment (−5 to +5) + MoS adj (−10 to +12)\n"
                   "+ Early Mover +5 − Risk −10.\n"
                   "Spike Score is shown beside it and is NOT part of it.\n"
                   "v10.9 Forensic Quality Adjustment (max +8, min −10):\n"
                   "  Altman Z ≥3: +3 | <1.8: −5\n"
                   "  Earn Quality HIGH: +2 | LOW: −3\n"
                   "  ND/EBITDA <1: +1 | >5: −2\n"
                   "  Int Coverage >5x: +2 | <1.5x: −3\n"
                   "BUY cutoffs by cap: LARGE≥60, MID≥63, SMALL≥66, MICRO≥70.\n"
                   "Sentiment: news, FII, promoter and insider signals. Good ones\n"
                   "only add points, bad ones only take them; none = no effect."),
    "Early Entry /100": ("≥50 Early Mover · ≥35 Ahead of Consensus",
                         "Detects stocks 4–12 weeks BEFORE institutional coverage.\n"
                         "Key triggers: Vol+RSI, Trend Confluence, Momentum,\n"
                         "52W Breakout, Inst Footprint,\n"
                         "Score Convergence, FII/Promoter Accum, Dual-Listed.\n"
                         "≥50 EARLY MOVER, ≥35 Ahead of Consensus, <35 Emerging.\n"
                         "Low EE on Gold is OK — two archetypes: MOMENTUM and VALUE.\n"
                         "See Tooltip Reference for all 12 signals."),
    "Spike Score /6": ("≥2 notable · ≥4 strong · 6 very rare",
                       "Six momentum triggers — how many fire simultaneously.\n"
                       "T1: CMP near 52W High + vol>2×. T2: MACD+ST=BUY + vol>1.5×.\n"
                       "T3: ADX>25 + delivery>60%. T4: RSI 45–65 + vol>2×.\n"
                       "T5: vol>3× + delivery>60%. T6: 2w_chg>3% + 2w>4w + vol>1.5×.\n"
                       "Suppressed to 0 if pledge>20% or Altman<1.81 or Beneish>-1.78.\n"
                       "Guard re-evaluated with FRESH forensics post-Section 5A.5\n"
                       "to prevent stale spike_suppressed flags (BANARISUG-class\n"
                       "false suppression on stocks where forensics weren't computed\n"
                       "yet at the original 3H guard pass).\n"
                       "Low Spike on a Gold stock is fine (VALUE archetype)."),
    "Spike /6": ("≥2 notable | ≥4 strong | 6 very rare",
                 "Six momentum triggers — how many fire simultaneously.\n"
                 "Suppressed to 0 if pledge>20% or Altman/Beneish flags active.\n"
                 "Low Spike on Gold is OK — pure-value candidates qualify\n"
                 "on fundamentals + MoS + safety without momentum signals."),
    "Storm Score /10": ("≥8 Storm Safe | ≥5 Moderate | <5 High Risk",
                        "Defensive quality — how safe in a market crash?\n"
                        "Beta<0.8 +2, D/E<0.3 +2, FCF positive +2, Div yield>2% +1,\n"
                        "Rev growth>10% +1, Margin Expansion +1,\n"
                        "Promoter QoQ up +1, FII buying 3Q +1.\n"
                        "A description, not a buy signal (no Gold condition since v17.26)."),
    "Storm /10": ("≥8 Storm Safe | ≥5 Moderate | <5 High Risk",
                  "Defensive quality — higher score = more resilient in downturns."),
    # v12.5: F-Score column renamed to Piotroski F /9 (matches Full
    # Dashboard); the tooltip entry that used to live here was removed.
    # The Piotroski F /9 tooltip below now serves both sheets.

    # ── Price / momentum ────────────────────────────────────────────────────
    "CMP (₹)": ("Current market price",
                "Compare with CFV. CMP<CFV=undervalued (buying opportunity)."),
    "Day Chg %": ("Today's move | >+3% strong | <−3% weak",
                  ">5% may trigger circuit rules on some counters."),
    "52W High (₹)": ("52-week peak — CMP near here = breakout",
                    "CMP near 52W High = breakout territory (T1 spike fires)."),
    "52W Low (₹)": ("52-week floor — value or continued decline",
                   "Verify fundamentals before buying near 52W Low."),
    "Vol Spike (×50D)": ("≥2× unusual | ≥3× institutional",
                         "1×: Normal | 1.5–2×: Above avg | 2–3×: Unusual | >3×: Major event"),
    "Delivery %": ("≥60% institutional · <40% speculative",
                   "Share of traded volume actually delivered (not intraday).\n"
                   "≥70% strong institutional conviction. 40–70% mixed.\n"
                   "<40% mostly speculative — caution.\n"
                   "Sentiment impact: >70%: +4, >60%: +2, <30%: −3."),
    "Beta": ("1.0 = moves with the market | <0.8 defensive | >1.5 volatile",
            "How far the stock tends to move when the Nifty 50 moves 1 %.\n"
            "Regression on the last 252 trading days, pulled one third toward 1.\n"
            "<0.8: +2 Storm, +5 Safety | >1.5: −5 Safety. Sets the DCF rate (6 % + beta × 5.5 %).\n"
            "'—' = under 60 usable days; scored as 1.0."),
    "Chg% [2-Weekly]": ("2-week return | >3% strong momentum",
                        ">2%: EE Momentum signal fires. 2W>4W = accelerating (bullish).\n"
                        "'—' = the stock has not traded that long (also 4 / 6 / 8 weeks)."),
    "Chg% [4-Weekly]": ("4-week return | 2W>4W = acceleration",
                        "2W>4W = accelerating | 2W<4W = decelerating"),
    "Chg% [6-Weekly]": ("6-week trend",
                        "Positive + rising across 2W/4W/6W/8W = sustained uptrend."),
    "Chg% [8-Weekly]": ("8-week return | best for trend direction",
                        "Consistently positive = confirmed uptrend."),
    "Chg% [2-Wk]": ("2-week return | >3% strong",
                    ">2%: EE Momentum signal fires."),
    "Chg% [4-Wk]": ("4-week return | 2W>4W=acceleration",
                    "2W>4W=accelerating | 2W<4W=decelerating."),
    "Chg% [6-Wk]": ("6-week trend",
                    "Positive + rising across 2W/4W/6W/8W = sustained uptrend."),
    "Chg% [8-Wk]": ("8-week return | best for trend direction",
                    "Consistently positive = confirmed uptrend."),

    # ── Fair value & valuation ──────────────────────────────────────────────
    "CFV (₹)": ("Composite Fair Value (7 models)",
                "Weights: M1 DCF 30%, M2 Graham 15%, M3 PE 20%, M4 PB 15%,\n"
                "M5 EV/EBITDA 10%, M6 DDM 5%, M7 PEG 5%.\n"
                "CMP<CFV = undervalued. CMP>CFV = overvalued.\n"
                "Session 19 safety caps: M1 DCF capped at 4× CMP,\n"
                "composite CFV capped at 3× CMP.\n"
                "Prevents low-beta stocks with tiny terminal-value denominators\n"
                "from producing implausible 5×–10× fair values.\n"
                "v12.2: M3/M4/M5 sector resolution rewritten — production sector\n"
                "strings (Basic Materials, Industrials, Communication Services,\n"
                "Consumer Cyclical/Defensive, Financial Services, Real Estate)\n"
                "now canonicalize via SECTOR_ALIASES before substring matching\n"
                "against benchmark multipliers, so 31 of 100 stocks no longer\n"
                "silently fall through to defaults.\n"
                "v12.3 Round 2: M5 now uses proper EV math (annual_ebitda ×\n"
                "sector_mult − net_debt) when full data available; banks/NBFCs/\n"
                "insurance correctly skip M5 entirely. M7 PEG_BENCHMARK = 1.0\n"
                "made explicit constant (was implicit)."),
    'FV Low (₹)': ('Lower end of what the fair-value models say',
        'A quarter of the models are below this value (but never above CFV).\n'
        'A wide gap between FV Low and FV High means the models disagree:\n'
        'then CFV and MoS % are a rough guess, not a price.\n'
        'Until v17.26 it was always CFV × 0.85.'),
    'FV High (₹)': ('Upper end of what the fair-value models say',
        'A quarter of the models are above this value (but never below CFV).\n'
        'Read it together with FV Low.\n'
        'Until v17.26 it was always CFV × 1.15.'),
    "MoS %": (">25% strong buy · <−15% overvalued · '—' = no FV available",
              "Margin of Safety = (CFV − CMP) / CMP × 100.\n"
              ">40% Exceptional (+12), >25% Strong (+8), 10–25% Adequate (+4).\n"
              "−15 to −30% Overvalued (−5), <−30% Significant premium (−10).\n"
              "Effectively capped near 200% because CFV is capped at 3× CMP\n"
              "(Session 19 safety net). If MoS ≈200%, verify inputs rather\n"
              "than treating it as a guaranteed bargain.\n"
              "Above 40% a stock is not a Gold pick (v17.25): on past prices\n"
              "the biggest \"discounts\" did worse, not better.\n"
              "\n"
              "v13.x: Renders '—' (not a number) when CFV cannot be computed —\n"
              "typical for ETFs / index funds / very thin-data instruments.\n"
              "Pre-fix the cell would show '-100%' as a math artifact of\n"
              "(0-CMP)/CMP×100, paired with a 'SIGNIFICANT PREMIUM' label —\n"
              "misleading readers to think the stock is 100% overvalued when\n"
              "the truth is 'we can't value it with our model set'."),
    "MoS Label": ("Valuation summary (* = capped CFV, † = thin-FV evidence, '—' = no FV)",
                  "EXCEPTIONAL >40% | STRONG >25% | ADEQUATE >10% | THIN 0-10%\n"
                  "SLIGHT PREMIUM −10% to 0% | SIGNIFICANT PREMIUM <−10%\n"
                  "v12.5: trailing `*` (e.g., 'EXCEPTIONAL*') means CFV was\n"
                  "clipped to 3× CMP — the underlying models projected even\n"
                  "higher upside but the safety cap fired. Treat with extra\n"
                  "scrutiny: the model average is unusually optimistic.\n"
                  "v12.6: trailing `†` (e.g., 'EXCEPTIONAL†') means CFV was\n"
                  "based on fewer than 3 valuation models (M1–M7) firing —\n"
                  "the FV evidence is thin. The CFV value is still shown so\n"
                  "you can decide for yourself, but the automatic +score bonus\n"
                  "(+4 to +12) is suppressed in composite_score to prevent\n"
                  "thin-evidence false BUYs. Markers can stack: '*†' means\n"
                  "BOTH conditions fired — treat with extreme caution.\n"
                  "v13.x: Renders '—' (matching MoS %) when CFV is unavailable\n"
                  "— the labels above are meaningless without a CFV anchor."),
    # v10.8: 'Upside to FV %' and 'Upside %' removed entirely — duplicated MoS %
    # (same formula, same number). MoS % is the single source of truth now.
    "M1: DCF FV (₹)": ("Discounted Cash Flow fair value — 30% weight in CFV",
                       "Projects 10 years of free cash flow and discounts at WACC.\n"
                       "Best for mature, cash-generating businesses.\n\n"
                       "Session 19 cap: M1 is limited to 4× CMP to prevent unrealistic\n"
                       "valuations when low-beta inputs (e.g., SBIN with β=0.2) inflate\n"
                       "the DCF output to absurd levels. Capping here also protects the\n"
                       "composite CFV (which is separately capped at 3× CMP)."),
    "M2: Graham FV (₹)": ("Benjamin Graham formula — 15% weight in CFV",
                          "Classic value formula: FV = √(22.5 × EPS × BVPS)\n"
                          "Conservative — rewards stable earnings + book value."),
    "M3: PE FV (₹)": ("Sector-relative P/E fair value — 20% weight in CFV",
                      "FV = EPS × sector median P/E.\n"
                      "Shows 0 when EPS negative.\n"
                      "v12.2: 28 sector benchmarks (Banks 18, Tech 30, FMCG 45,\n"
                      "Steel 10, Metals 12, Realty 25, Telecom 22 etc.).\n"
                      "Production sector strings canonicalize through\n"
                      "SECTOR_ALIASES — e.g., 'Basic Materials' → Metals (PE 12),\n"
                      "'Industrials' → Infra (PE 22), 'Communication Services' →\n"
                      "Telecom (PE 22). 'General' falls to default 25 by design."),
    "M4: PB FV (₹)": ("Price/Book fair value — 15% weight in CFV",
                      "FV = Book Value × sector median P/B.\n"
                      "Most useful for banks, NBFCs, and asset-heavy businesses.\n"
                      "v12.2: 28 sector benchmarks. Same SECTOR_ALIASES path as\n"
                      "M3 — Basic Materials gets PB 1.5 (Metals), Industrials\n"
                      "gets PB 2.5 (Infra), Communication Services gets PB 2.5\n"
                      "(Telecom). BVPS fallback derives from close/PB if missing."),
    "M5: EV FV (₹)": ("EV/EBITDA fair value — 10% weight in CFV",
                      "Capital-structure neutral — useful when debt levels vary widely.\n"
                      "v12.3 Round 2: proper EV-based formula primary —\n"
                      "  fair_per_share = CMP × ((annual_ebitda × sector_mult\n"
                      "                            − net_debt) / mcap_cr)\n"
                      "Three-tier dispatch:\n"
                      "  Tier 1 (proper): when q_ebitda_cr + total_debt_cr +\n"
                      "    cash_cr + mcap_cr all available\n"
                      "  Tier 2 (shortcut): legacy v12.2 formula as fallback\n"
                      "  Tier 3 (skip): Banks/NBFCs/Insurance always (EV/EBITDA\n"
                      "    isn't meaningful for financials)\n"
                      "v12.2: 28-sector benchmarks (Tech 22, FMCG 30, Steel 5,\n"
                      "Banks 12, Realty 12) + SECTOR_ALIASES canonicalization."),
    "M6: DDM FV (₹)": ("Dividend Discount Model — 5% weight in CFV",
                       "Only meaningful for consistent dividend payers.\n"
                       "Gordon Growth: FV = D1 / (r - g).\n"
                       "v12.2 fix: removed the 2% growth floor that previously\n"
                       "inflated FV for stocks with declining earnings. A stock\n"
                       "with pat_yoy=-20 now correctly gets 0% div growth (was\n"
                       "getting 2% before). Yield range gate: 0.1% < yield < 15%."),
    "M7: PEG FV (₹)": ("Growth-adjusted P/E fair value — 5% weight in CFV",
                       "Rewards genuine growth companies at reasonable multiples.\n"
                       "Formula: EPS × growth_pct × PEG_BENCHMARK.\n"
                       "v12.3 Round 2: PEG_BENCHMARK = 1.0 made an explicit named\n"
                       "constant (Lynch's rule: stock fair when PEG = 1.0).\n"
                       "Mathematically identical to v12.2 but constant is now\n"
                       "tunable — value-tilted setups could use 0.8, growth\n"
                       "setups 1.2.\n"
                       "Shows 0 when earnings growth negative.\n"
                       "v12.2 unit guard: skips when growth < 1.0 (catches\n"
                       "decimal-fraction unit error)."),

    # ── Ratios ──────────────────────────────────────────────────────────────
    "P/E TTM": ("<20 cheap | 20–40 fair | >40 expensive",
                "Score: ≤20 = +12 | ≤40 = +7 | 41–60 = 0 | >60 = −8 | ≥500 = 0 (neutral).\n"
                "Source: yfinance .info['trailingPE'], put at the close of the trading\n"
                "day (v17.26.2; the same for P/B, P/S, FCF and dividend yield).\n"
                "Display: v10.16 shows '—' when raw value ≥ 500 — stocks\n"
                "with near-zero earnings produce mathematical PE ratios in\n"
                "the thousands (AMAGI hit 1,981 pre-fix). These aren't real\n"
                "'expensive' signals — they're arithmetic noise from tiny-EPS\n"
                "denominators. Real quality businesses never exceed PE 500,\n"
                "so the threshold preserves every plausible premium-growth\n"
                "case while honestly flagging 'valuation not meaningful here'.\n"
                "Scoring: v10.16 treats clamped noise (pe_num ≥ 500) as\n"
                "neutral, not penalised — 'unknown' not 'expensive'."),
    "P/E": ("<20 cheap | 20–40 fair | >40 expensive",
            "Price to Earnings (TTM). Score: ≤20 = +12 | ≤40 = +7 | >60 = −8.\n"
            "v10.16: display '—' when raw ≥ 500; scoring treats as neutral.\n"
            "(Same rationale as P/E TTM.)"),
    "Earn Yield %": (">6% undervalued vs bonds",
                     "EPS/CMP × 100. >6%: Cheap. Compare to 10Y bond yield.\n"
                     "No points of its own: it is 100 ÷ P/E, which is scored."),
    "P/CF": ("<15 value | >25 expensive",
            "More reliable than P/E (cash harder to fake)."),
    "PEG Ratio": ("<1 undervalued | >2 expensive | >8 disqualifies from Gold",
                  "P/E / Growth. <1: Undervalued (Peter Lynch favourite).\n"
                  "Source: yfinance .info['pegRatio'] primary; 4-tier\n"
                  "fallback computes PE / PAT-growth, PE / Rev-growth,\n"
                  "or PE / sustainable-growth (ROE × retention).\n"
                  "Display: shows '—' when any tier yields ≥ 50.\n"
                  "PEG beyond 50 means P/E divided by near-zero growth —\n"
                  "pure arithmetic noise, not a 'very expensive' signal.\n"
                  "Even extreme glamour stocks rarely exceed PEG of 10.\n"
                  "Gold-tier gate: PEG ≤ 8 (or missing/≤0 passes —\n"
                  "permissive on loss-makers and stocks without ratios)."),
    "PEG": ("<1 undervalued | >2 expensive | >8 disqualifies from Gold",
            "P/E / Growth. <1: Undervalued.\n"
            "Display: '—' when value ≥ 50 (near-zero growth → arithmetic noise)."),
    "P/B": ("<2 value | >5 expensive",
            "<1: Below asset value | >5: Only justified by very high ROE.\n"
            "Source: yfinance .info['priceToBook'], checked against the company's totals:\n"
            "after a split or bonus it is put on the new number of shares; when the\n"
            "totals contradict it, it shows '—' (v17.26.1).\n"
            "Display: v10.16 shows '—' when raw value ≥ 500 — tiny book-value\n"
            "denominators produce mathematical P/B in the thousands that\n"
            "carry no real 'overvalued' signal."),
    "P/S": ("<3 cheap | >10 expensive",
            "Useful when P/E unavailable.\n"
            "Source: yfinance .info['priceToSalesTrailing12Months'].\n"
            "Display: v10.16 shows '—' when raw value ≥ 500."),
    "EV/EBITDA": ("<12 value | >20 expensive",
                  "IT: 20 | Pharma: 18 | FMCG: 30 | Banks: 12 | Metals: 8.\n"
                  "Source: yfinance .info['enterpriseToEbitda'].\n"
                  "Display: v10.16 shows '—' when raw value ≥ 500 — near-zero\n"
                  "EBITDA produces mathematical EV/EBITDA in the thousands\n"
                  "(RHETAN hit 1,352 pre-fix). These aren't real 'expensive'\n"
                  "signals — they mean EBITDA ≈ 0, valuation undefined.\n"
                  "Even richly-valued growth names rarely exceed 50x."),
    "ROE %": (">20% excellent | <10% weak (disqualifies from Gold tier)",
             "Score: >20% = +12 | >10% = +6 | <5% = −5.\n"
             "Source: yfinance .info['returnOnEquity'] × 100 when\n"
             "available; else derived as Earnings Yield × P/B when\n"
             "both are positive (ROE ≈ EPS/BVPS).\n"
             "Stored as a numeric float so Excel sort/filter/conditional-\n"
             "formatting work correctly on this column.\n"
             "Gold-tier gate: ROE ≥ 10% (or missing passes).\n"
             "Shows '—' when neither direct nor derivable."),
    "ROCE %": (">15% good capital allocation",
               "Return on Capital Employed. ROCE > cost of capital = value-creating.\n"
               "Not available from yfinance; derived from ROE + leverage."),
    "ROA %": (">10% efficient | <5% poor",
             "Low for Banks/Utilities is normal.\n"
             "Source: yfinance .info['returnOnAssets'] × 100 when\n"
             "available; else derived as ROE / (1 + D/E).\n"
             "Display: v10.15 FIX #1 stores as FLOAT (was string).\n"
             "v12.4: clamped to ±100 % — yfinance occasionally returns\n"
             "absurd values for finance/NBFC stocks (M&MFIN had 189 %)."),
    "Gross Mgn %": (">40% strong moat | >20% decent",
                    "Score: >40% = +8 | >20% = +4\n"
                    "v12.4: clamped to [0, 100] %."),
    "EBITDA Mgn %": (">25% excellent | >15% good",
                     ">30%: Excellent | >20%: Good | <10%: Tight\n"
                     "v12.4: clamped to ±100 %."),
    "NPM %": (">15% excellent | <5% thin",
             "Score: >15% = +8 | >5% = +4 | <0% = −8\n"
             "v12.4: clamped to ±100 %. yfinance occasionally feeds\n"
             "values >100 % on thin-revenue / one-time-gain rows\n"
             "(DGCONTENT 126 %, AMAGI 189 % pre-clamp)."),
    "NPM Q (latest) %": ("Most recent quarter margin vs TTM",
                 "Q(latest) > NPM(TTM): margins accelerating.\n"
                 "Source: (Quarterly PAT / Quarterly Revenue) × 100\n"
                 "from yfinance quarterly_income_stmt.\n"
                 "v12.6 (#11): renamed from 'NPM Q1 %' for chronological\n"
                 "clarity — old labels read L→R as Q1 Q2 Q3 suggesting\n"
                 "chronological, but Q1 was actually the LATEST quarter.\n"
                 "Display: v10.15 caps at ±500% — tiny-revenue denominator\n"
                 "(₹0.13 Cr quarterly rev for micro-caps like EMAMIREAL)\n"
                 "produced −762% NPM in prior runs. Same clamp pattern as\n"
                 "v10.14 CAGR fix."),
    "NPM Q-1 %": ("Previous quarter margin",
                 "Track Q-2 → Q-1 → Q(latest) trend. Source:\n"
                 "quarterly_income_stmt 2nd-most-recent quarter.\n"
                 "v12.6 (#11): renamed from 'NPM Q2 %'.\n"
                 "Display: v10.15 caps at ±500%\n"
                 "(EMAMIREAL Q-1 hit −387% pre-clamp)."),
    "NPM Q-2 %": ("Two quarters ago — rising = Margin Expansion",
                 "Rising Q-2 → Q-1 → Q(latest) triggers Margin Expansion = YES.\n"
                 "Source: quarterly_income_stmt 3rd-most-recent quarter.\n"
                 "v12.6 (#11): renamed from 'NPM Q3 %'.\n"
                 "Display: v10.15 caps at ±500% (EMAMIREAL Q-2 hit\n"
                 "−845% pre-clamp)."),
    "Margin Expansion": ("YES = 3 consecutive qtrs of rising NPM",
                         "Score: Fundamental +5 | Safety +3 | Storm +1."),

    # ── Growth ──────────────────────────────────────────────────────────────
    "Rev CAGR 1Y %": (">20% high growth | >10% good",
                      "1Y > 3Y CAGR = growth accelerating.\n"
                      "Source: latest FY revenue ÷ prior FY revenue − 1\n"
                      "(discrete annual fiscal-year growth, from yfinance's\n"
                      "income_stmt table). Differs from 'Rev YoY %' which uses\n"
                      "rolling TTM growth from .info['revenueGrowth']. A large\n"
                      "divergence between the two usually means the company\n"
                      "is mid-year with a strong/weak recent quarter.\n"
                      "Display: v10.14 caps at ±500% to prevent tiny-base\n"
                      "CAGR distortions (e.g., old base of ₹1 Cr)."),
    "Rev CAGR 3Y %": (">15% strong | >8% decent",
                      "Score: >15% = +5 | >8% = +3.\n"
                      "Source: latest FY revenue ÷ FY-3 revenue,\n"
                      "then ^(1/3) − 1. Requires ≥4 annual columns in\n"
                      "yfinance income_stmt; shows '—' if fewer (newer\n"
                      "IPOs). 3Y is more reliable than 1Y because it\n"
                      "smooths single-quarter distortions.\n"
                      "Display: v10.14 caps at ±500%."),
    "PAT CAGR 1Y %": (">20% strong earnings momentum",
                      "1Y > 3Y = accelerating profitability.\n"
                      "Source: latest FY PAT ÷ prior FY PAT − 1.\n"
                      "Shows '—' if any FY had loss (CAGR undefined).\n"
                      "Compare with 'PAT YoY %' which uses rolling TTM.\n"
                      "Display: v10.14 caps at ±500%."),
    "PAT CAGR 3Y %": (">20% compounder | >10% good",
                      "Score: >20% = +8 | >10% = +4.\n"
                      "Source: latest FY PAT ÷ FY-3 PAT, ^(1/3) − 1.\n"
                      "Shows '—' if any FY had loss OR if income_stmt\n"
                      "has <4 annual columns (common for new listings).\n"
                      "Best long-horizon compounding signal.\n"
                      "Display: v10.14 caps at ±500%."),
    "EBITDA CAGR 1Y %": (">15% strong operating growth",
                         "Score: >15% = +4 | >8% = +2.\n"
                         "Source: latest FY EBITDA ÷ prior FY EBITDA − 1.\n"
                         "EBITDA recovery from near-zero base can produce\n"
                         "outsized percentages — v10.14 caps at ±500% to\n"
                         "prevent tiny-base noise. Real sustained EBITDA\n"
                         "CAGR rarely exceeds 100%."),
    'Rev YoY %': ('>10% growing | <0% declining',
        'Sales of the latest quarter against the same quarter a year before,\n'
        "worked out from the quarterly statement; Yahoo's own growth figure\n"
        'only when the statement lacks one of the two quarters.\n'
        'Score: >15% = +5 | >8% = +3 | <−5% = −4. Capped at ±500%.'),
    'PAT YoY %': ('>20% strong | >10% good',
        'Net profit of the latest quarter against the same quarter a year\n'
        "before (statement first, Yahoo's figure as fallback).\n"
        'Score: >20% = +8 | >10% = +4 | >0% = +2 | <−10% = −7. Capped at ±500%.'),
    'Latest Qtr Rev (₹Cr)': ('Sales of the latest reported quarter',
        'The quarter that ends on the date in "Results Up To".\n'
        'Source: Yahoo quarterly statement, newest column.\n'
        'Until v17.26 this column was called Q3 and showed the quarter\n'
        'two before the latest one.'),
    'Latest Qtr PAT (₹Cr)': ('Net profit of the latest reported quarter',
        'Below 0 = a loss in that quarter.\n'
        'Source: Yahoo quarterly statement, newest column.'),
    'Latest Qtr EBITDA (₹Cr)': ('Operating profit of the latest reported quarter',
        'Before interest, tax and depreciation. The operating income row\n'
        'is used when EBITDA is not reported.\n'
        'Source: Yahoo quarterly statement, newest column.'),
    'Results Up To': ('Last day of the latest reported quarter',
        'Shows how old the results behind the figures are. Companies report\n'
        'up to 45 days after a quarter ends (60 days after March).'),

    # ── Balance sheet ───────────────────────────────────────────────────────
    'D/E Ratio': ('<0.3 excellent | >2 risky | >3 danger',
        '<0.3: +8 Fundamental, +2 Storm | 0.3–1: +4 | >2: −10 | >3: BS ALERT\n'
        '0 = no debt. "—" = not known, scored neither way.\n'
        'Until v17.26 a debt below 2% of equity was shown about 100 times\n'
        'too high (Cipla 1.97 instead of 0.02).'),
    "D/E": ("<0.3 excellent | >2 risky",
            "<0.3: +8 Fundamental, +2 Storm | >2: −10 | >3: BS ALERT"),
    'ND/EBITDA': ('<2 safe | >4 risky',
        'Net debt / EBITDA of the last 12 months = years to repay the debt.\n'
        'Safety score: <1: +5. Below 0 = more cash than debt.\n'
        '"—" for banks, lenders and insurers.'),
    'Int Coverage': ('>5 safe | <2 danger',
        'EBIT / interest expense. Higher = easier to service debt.\n'
        'Safety score: >10: +5 | 5–10: +2 | <2: danger | <1: critical.\n'
        '"—" for banks, lenders and insurers: interest is their business.'),
    "Current Ratio": (">2 healthy | 1–2 adequate | <1 risky",
                      "Score: >2 = +6 | >1.5 = +3 | <1 = −7"),
    "Quick Ratio": (">1 safe | <0.5 risky",
                    "(Current Assets − Inventory) / Current Liabilities"),
    "Cash (₹Cr)": ("Higher = stronger safety net",
                   "Safety score impact:\n"
                   "  Cash > Total Debt (NET CASH COMPANY) → +6\n"
                   "Cash reserves are the first line of defence in a downturn."),
    "Total Debt (₹Cr)": ("Lower = better | 0 = ideal",
                          "Compare with Cash and EBITDA."),
    "FCF (₹Cr)": (">0 cash generator | <0 cash consuming",
                  "Score: >0 = +2 Storm, +3 Safety | <0: cash consuming."),
    "FCF Yield %": (">6% undervalued | >3% fair",
                    "Score: >6% = +6 | >3% = +3 | <0% = −5"),
    "CCC Days": ("Lower / negative = more efficient ('—' for finance sector)",
                 "Cash Conversion Cycle = DIO + DSO − DPO.\n"
                 "Negative CCC = collects cash before paying suppliers.\n"
                 "Source: (inventory + receivables − payables) / revenue × 365\n"
                 "from yfinance balance_sheet + income_stmt (COGS used\n"
                 "when available, else revenue as proxy).\n"
                 "Display: v10.15 caps at ±500 days. Tiny-revenue denominators\n"
                 "previously produced 16,821 days (EMAMIREAL = 46 years —\n"
                 "arithmetic noise, not signal). If totalRevenue < 1000 the\n"
                 "computation is skipped entirely and shown as 0 or '—'.\n"
                 "v12.5: skipped entirely for Banks/NBFCs/HFCs/Insurance —\n"
                 "the metric is meaningless for finance-sector stocks (no\n"
                 "inventory; loans aren't 'receivables' in the same sense).\n"
                 "TATACAP showed 7,739 days, FUSION 3,216 in prior runs."),
    'Div Yield %': ('>2% good income | >4% check sustainability',
        'One year of dividends ÷ price, in percent. Yahoo has two\n'
        'figures for it; the one that fits profit × payout is used.\n'
        '>2%: +1 Storm Score.\n'
        '"—" = no dividend, or a figure the self-check left out.'),
    "Payout Ratio %": ("40–60% balanced | >80% unsustainable",
                       "30–60%: Balanced | >80%: Check FCF coverage."),
    "Capex / Rev %": ("<5% asset-light | >15% capital-heavy",
                      "<3%: Asset-light = high FCF."),

    # ── Ownership ───────────────────────────────────────────────────────────
    'Promoter %': ('>50% aligned | <20% concern',
        "Upright = from the company's filing with NSE (NIFTY 500 stocks).\n"
        "Grey italics = Yahoo's estimate, which can be many points off.\n"
        '0 = the company has no promoter (ITC, HDFC Bank, L&T).\n'
        'Score: >50% = +5 | >35% = +2 | below 20% (and not 0) = −3.'),
    "Pro QoQ Δ": (">0.3% buying signal | negative = selling",
                  "Newest promoter filing with NSE minus the filing one quarter earlier.\n"
                  "Sentiment score impact:\n"
                  "  >+0.5%: Promoters buying → +5\n"
                  "  <−0.5%: Promoters selling → −5\n"
                  "Storm score also +1 if >0.3%.\n"
                  "0 = measured, no change.\n"
                  "'—' = outside the NIFTY 500, or no pair of filings in the snapshot.\n"
                  "v17.24: Yahoo's insider estimate is no longer used for this; it was\n"
                  "more than 1 point off the filing on 84 of 130 stocks."),
    "Pledge %": ("0% ideal | >10% watch | >20% RED FLAG",
                 "Safety score impact:\n"
                 "  0%: Clean cap structure → +4 (rewarded, not just neutral)\n"
                 "  10–20%: Watch → −7\n"
                 "  >20%: RED FLAG → −15, plus suppresses ALL spike signals.\n"
                 "Source: NSE bulk pledge data (percSharesPledged). NSE does not\n"
                 "serve cloud runners, so the value arrives via the local\n"
                 "snapshot (data/nse_snapshot.json) — used only when ≤ 14 days old,\n"
                 "and only to fill blanks. Row 2 of the Full Dashboard shows when\n"
                 "the snapshot was fetched and how old it is.\n"
                 "'—' = no NSE pledge record (most companies pledge nothing) or\n"
                 "the snapshot is stale. Gold requires Pledge ≤ 10%; '—' is\n"
                 "treated as 0 by the guards (safe default)."),
    "Pledge Direction": ("FALLING = positive | RISING = risk",
                          "Trend in promoter share pledge over time.\n"
                          "FALLING: Pledge dropped — promoters repaying loans (positive).\n"
                          "RISING: Pledge rose — more shares pledged (risk).\n"
                          "STABLE: Pledge unchanged at a non-zero level.\n"
                          "Compares today's NSE pledge % with the one stored 80–130 days ago.\n"
                          "— : either value is missing or 0.\n"
                          "Before v17.24 every pledged stock with 90 days of history read FALLING."),
    "FII %": (">15% institutional backed",
              ">25%: High global interest | Rising FII = strong signal."),
    "FII QoQ Δ": (">1% accumulation | <−1% selling",
                  "+8 EE if >1% | +1 Storm if >0.3%.\n"
                  "Yahoo's institutional holding (FII + DII) now minus the same figure\n"
                  "stored 80–130 days ago. '—' when none is stored (v17.24)."),
    "DII %": (">10% domestic confidence",
              "Rising DII + FII = dual institutional accumulation = bullish.\n"
              "No free source today: NSE's public shareholding endpoint gives\n"
              "promoter vs public only (the old corp-info DII field is\n"
              "retired), and yfinance heldPercentInstitutions is FII+DII\n"
              "combined. Shown as '—' rather than derived from the public\n"
              "bucket, which would be a made-up number."),
    "DII QoQ Δ": (">0.5% domestic accumulation",
                  "Domestic institutional (MF/insurance) holding change.\n"
                  "Sentiment score impact:\n"
                  "  >+0.5%: Strong DII accumulation → +6\n"
                  "  +0.3–0.5%: Moderate accumulation → +4\n"
                  "  <−0.3%: DII distribution → −3.\n"
                  "Display: '—' — DII % has no free source (see DII %), so\n"
                  "the quarterly change cannot be computed."),
    "Public Float %": ("% held outside promoter AND institutions",
                       "= 100 − Promoter % − institutional holding (yfinance,\n"
                       "FII + DII combined). NOT the exchange 'free float', which\n"
                       "also counts institutions: a large cap with heavy FII/DII\n"
                       "ownership shows a low value here without any manipulation\n"
                       "risk. Read it together with Promoter % and FII %."),

    # ── Forensics ───────────────────────────────────────────────────────────
    "Piotroski F /9": ("≥7 strong · ≤3 weak",
                       "9 criteria across Profitability (4), Leverage/Liquidity (3),\n"
                       "Efficiency (2). 8–9 Excellent, 6–7 Good, ≤3 Avoid.\n"
                       "Safety impact: F≥7 → +6, F=5–6 → +3.\n"
                       "Computed from free yfinance data (Session 14+20);\n"
                       "typical run distribution: 4–8, quality stocks 6–8."),
    'Altman Z': ('>2.99 safe | <1.81 distress zone (capped at 10)',
        '<1.81: counts as a warning (no Gold, −10 on the score).\n'
        'Uses a full year of sales; until v17.26 it used one quarter, which\n'
        'put refiners and traders in the distress zone.\n'
        '"—" for banks, lenders and insurers: the model was not made for them.\n'
        '"—" also when the balance sheet is not available.'),
    'Data Check': ('Do the figures of this stock agree with each other?',
        'OK = every figure that can be worked out twice gives about the same.\n'
        '"Left out: …" = two sources contradict each other; the figure shows\n'
        '"—" and is not scored. Checked: ROE, D/E, dividend yield, FII %,\n'
        '52-week range.\n'
        '"Nothing to compare" = no second source for this stock today.\n'
        'OK does not prove a figure right: both sources can share a mistake.'),
    "Beneish M": ("<−1.78 acceptable | >−1.78 likely manipulation",
                  "Beneish (1999) defines two thresholds:\n"
                  "  • M > -2.22 = possible manipulator (50%+ probability)\n"
                  "  • M > -1.78 = likely manipulator (80%+ probability)\n"
                  ">-1.78 triggers anti-trigger guard (Spike suppressed).\n"
                  "Real 8-variable Beneish (1999) formula:\n"
                  "  M = -4.84 + 0.92·DSRI + 0.528·GMI + 0.404·AQI\n"
                  "      + 0.892·SGI + 0.115·DEPI - 0.172·SGAI\n"
                  "      + 4.679·TATA - 0.327·LVGI\n"
                  "Each index compares current year to prior year using\n"
                  "yfinance balance-sheet, income-statement, and cashflow\n"
                  "feeds. DSRI flags revenue stuffing (receivables growing\n"
                  "faster than sales), TATA flags accruals divergence from\n"
                  "cash flow. Falls back to 3-bucket accrual proxy when\n"
                  "only current-year data available (newly-listed stocks,\n"
                  "sparse small-caps). Column displays '—' (em-dash) when\n"
                  "total_assets unavailable."),
    "Earn Quality": ("HIGH = cash-backed earnings",
                     "CFO / annualized-PAT ratio bucketed into HIGH / MODERATE / LOW.\n"
                     "HIGH (≥0.8): Cash flow matches profits — healthy earnings.\n"
                     "MODERATE (0.5-0.8): Some divergence — worth monitoring.\n"
                     "LOW (<0.5): Accounting concern — profits aren't backed by cash.\n"
                     "— : PAT is zero/negative (ratio undefined).\n"
                     "v12.9: PAT now annualized (q_pat × 4) to match yfinance's\n"
                     "annual CFO. Pre-v12.9 used quarterly PAT directly,\n"
                     "giving 4× inflated ratios that falsely scored 70% of\n"
                     "stocks as HIGH (NESTLEIND showed ratio 4.41,\n"
                     "JKCEMENT 4.73, etc.)."),

    # ── Catalysts ───────────────────────────────────────────────────────────
    "OB/Bill Ratio": (">1 strong pipeline | >3 excellent visibility",
                      ">3: 3+ year revenue visibility. For infra/defence/engineering."),
    "Pipeline Vis": ("HIGH = strong revenue visibility",
                     "HIGH: Strong order book or recurring revenue."),
    "L1 Wins 90D": ("Recent govt contract wins", ">3: Active and winning bidder."),
    "L1 Est (₹Cr)": ("Estimated govt contract value",
                     "Higher = more near-term revenue locked in."),
    "New Mkt Entry": ("YES = new revenue stream potential",
                      "YES: New geography or product launch."),

    # ── Signals ─────────────────────────────────────────────────────────────
    "Early Signals": ("Signals fired today — more = higher conviction",
                      "EE + spike signals: VOL SURGE + RSI | TREND CONFLUENCE\n"
                      "TECHNICAL BREAKOUT | INSTITUTIONAL FOOTPRINT | 52W BREAKOUT"),
    "Sector Stage": ("Stage 2 = best entry | Stage 4 = avoid / exit",
                     "STAGE 1 EARLY ACCUM: Smart money entering\n"
                     "STAGE 2 CONFIRMED UPTREND: All signals aligned (BEST ENTRY)\n"
                     "STAGE 3 MOMENTUM PEAK: Overbought (caution)\n"
                     "STAGE 4 DISTRIBUTION: Smart money exiting (avoid)\n"
                     "NEUTRAL: No clear stage yet (insufficient signals)."),
    "Smart Money": ("ACCUMULATION = institutional buying",
                    "Possible values:\n"
                    "HIGH DELIVERY BUYING: delivery >70% + good volume.\n"
                    "RSI ACCUMULATION ZONE: RSI 50–65 + sideways action.\n"
                    "INST ACCUMULATION: block deals + delivery uptick.\n"
                    "INSIDER BUYING: promoter/director buys on record.\n"
                    "FII/PROMOTER BUYING: QoQ holding up (paid data).\n"
                    "NEUTRAL: none of the above."),

    # ── Technical ───────────────────────────────────────────────────────────
    "SMA 200": ("CMP > SMA200 = bull trend confirmed",
                "200-Day SMA — the long-term trend anchor.\n"
                "Technical score impact (new):\n"
                "  CMP > SMA200 × 1.02 (clearly above) → +3\n"
                "  CMP < SMA200 × 0.98 (clearly below) → −3\n"
                "Golden Cross (50>200) = major buy | Death Cross = major sell."),
    "Supertrend": ("BUY=uptrend | SELL=downtrend | NEUTRAL=sideways",
                   "BUY: Price > SMA20 + 0.5×ATR14 | SELL: Price < SMA20 − 0.5×ATR14"),
    "ADX": (">25 strong trend | <20 weak / sideways",
            "Measures TREND STRENGTH (not direction).\n"
            "'—' = fewer than 28 trading days, not scored.\n"
            "Technical score impact:\n"
            "  >30: Established trend → +7\n"
            "  25–30: Strong → +5\n"
            "  20–25: Moderate → +2\n"
            "  <20: Weak / sideways → 0"),
    "RSI (14)": ("45–65 sweet spot · >70 overbought · <30 oversold",
                 "Technical score impact:\n"
                 "60–70 SWEET SPOT → +10 (strongest reward).\n"
                 ">70 Overbought → +8 (rewarded but capped).\n"
                 "50–60 Mildly bullish → +4.\n"
                 "40–50 Mildly bearish → −4. <40 Bearish → −8.\n"
                 "45–65 is also the entry zone for spike trigger T4.\n"
                 "'—' = fewer than 20 trading days or no price movement: not scored."),
    "MACD Signal": ("BUY = bullish crossover | SELL = bearish",
                    "BUY: +6 Technical | SELL: −6 Technical"),
    "Stoch %K": ("20–40 accumulation zone | >80 overbought",
                 "20–40: Accum zone (+5) | >80: Overbought (−3) | '—': not known, not scored"),
    "MFI": (">60 money inflow | <30 outflow",
            ">60: +4 Technical | <30: −3 Technical | '—': not known, not scored"),
    "OBV Signal": ("RISING = accumulation | FALLING = distribution",
                   "RISING: +4 Technical | FALLING: −4 Technical"),
    "Above VWAP": ("YES = institutional support | NO = weak",
                   "YES: +4 Technical | NO: −2 Technical | '—': not known, not scored"),
    "Chart Pattern": ("Today's candle pattern from OHLC",
                      "Detected from OHLC + previous close. Possible values:\n"
                      "BULLISH / BEARISH CANDLE (close vs open vs prev close).\n"
                      "DOJI (indecision), HAMMER (bullish reversal signal).\n"
                      "HANGING MAN / SHOOTING STAR (bearish reversal).\n"
                      "UPPER / LOWER CIRCUIT (hit price band).\n"
                      "NEUTRAL (sideways). '—' (OHLC incomplete)."),
    "Pattern": ("Today's candle pattern from OHLC",
                "Same as Chart Pattern, abbreviated for Gold sheet.\n"
                "Values: BULLISH / BEARISH CANDLE, DOJI, HAMMER,\n"
                "HANGING MAN, SHOOTING STAR, UPPER / LOWER CIRCUIT,\n"
                "NEUTRAL, '—'."),

    # ── Support / resistance ────────────────────────────────────────────────
    "Support 1 (₹)": ("Nearest support = buy zone floor",
                      "20-day rolling low. Breach = bearish. Used for Stop Loss."),
    "Support 2 (₹)": ("Major floor — prior 52-week low",
                      "Lowest price in the 252 trading days BEFORE the\n"
                      "most recent 20 — i.e., the prior major floor.\n"
                      "v12.4: excludes the last 20 days so a fresh\n"
                      "breakdown to a new low doesn't make S1 == S2.\n"
                      "Falls back to '—' for stocks with < 80 days\n"
                      "of price history, and (v17.21) when the price has\n"
                      "already fallen BELOW it — a broken floor is not support."),
    "Resist 1 (₹)": ("First resistance — 20-day high",
                     "20-day rolling high. Breakout with volume = bullish.\n"
                     "Not the Target: since v17.8.1 the Target is a multiple\n"
                     "of the stop distance."),
    "Resist 2 (₹)": ("Major supply ceiling — prior 52-week high",
                     "Highest price in the 252 trading days BEFORE the\n"
                     "most recent 20 — i.e., the prior major ceiling.\n"
                     "v12.4: excludes the last 20 days so a fresh\n"
                     "breakout to a new high doesn't make R1 == R2\n"
                     "(the v10.9 logic collapsed for 87.9 % of rows\n"
                     "when the 52-week max landed inside the last 20 d).\n"
                     "Falls back to '—' for stocks with < 80 days\n"
                     "of price history, and (v17.21) when the price is\n"
                     "already ABOVE it — a cleared ceiling is not resistance."),

    # ── Balance sheet health ────────────────────────────────────────────────
    "BS Health Flag": ("HEALTHY = safe | WATCH = monitor | ALERT = danger",
                       "HEALTHY: No red flags\n"
                       "WATCH: One concern (D/E>2 or low liq or neg FCF)\n"
                       "ALERT: Serious (pledge>20% or D/E>3 or leveraged + neg FCF)"),
    "BS Health Note": ("Explains the health flag",
                       "Examples: NET CASH COMPANY | HIGH D/E 2.5× | NEGATIVE FCF | HIGH PLEDGE"),

    # ── Trade plan ──────────────────────────────────────────────────────────
    "Entry Range (₹)": ("Buy zone = CMP −2% to +1%",
                         "Avoid chasing if CMP moves significantly above upper bound.\n"
                         "For a stock you already hold (an open Gold position), all\n"
                         "trade-plan columns show the levels logged on the day it was\n"
                         "recommended — the ones the tracker uses (v17.21)."),
    "Stop Loss (₹)": ("Multi-factor SL — exit if CMP closes below this level",
                       "SL % = ATR-14 % × (horizon multiplier + sector tier) × regime.\n"
                       "  horizon: SHORT 2.5× · POSITIONAL 3.5× · LONG 5×\n"
                       "  regime: ATR ≥ 1.2× its 252-day average → ×1.1;\n"
                       "          ≤ 0.8× → ×0.9\n"
                       "Floored at volume-confirmed support; bounded 4.5%–15%;\n"
                       "SHORT TERM never wider than 7%. Frozen at log time.\n"
                       "Trailing stop (outcome tracker): peak ≥ +15% locks +5%,\n"
                       "≥ +20% → +9%, ≥ +25% → +12%; break-even only after a\n"
                       "≥ +12% peak AND 10 days held. Never risk >2–3% of portfolio.\n"
                       "A gap below the stop fills at the open (loss > SL %).\n"
                       "Held stocks show the stop logged at recommendation time."),
    "Target (₹)": ("Single price target = regime multiplier × SL distance",
                     "Target % = 1.3 × SL % in a calm regime, 1.5 × normal,\n"
                     "1.8 × volatile (the stock's ATR-14 vs its 252-day average),\n"
                     "with a +50% sanity ceiling. Fair value and horizon caps no\n"
                     "longer set the target. The multipliers are starting values —\n"
                     "review them once ~30 picks have closed.\n"
                     "Held stocks show the Target logged at recommendation time."),
    "Time Horizon": ("How long the system claims to hold this pick",
                     "Time-horizon classification at recommendation time, set by the\n"
                     "pipeline based on verdict + spike + supertrend + MACD signals:\n"
                     "  SHORT TERM = BUY + Spike count ≥ 2 (high-momentum entry)\n"
                     "  POSITIONAL = BUY + supertrend BUY + MACD BUY (confirmed trend)\n"
                     "             OR BUY + Score ≥ 68 (high-conviction)\n"
                     "             OR WATCHLIST\n"
                     "  LONG TERM  = any other BUY (gradual re-rating)\n"
                     "             OR NEUTRAL / OVERVALUED / AVOID\n"
                     "  (Gold picks are always BUY.)\n"
                     "\n"
                     "v14.1: Drives the per-recommendation expiry window in the\n"
                     "outcome tracker (when 90 days isn't right for SHORT or LONG plays):\n"
                     "  SHORT TERM  → expiry 30 days  (upper bound of '2-4 weeks')\n"
                     "  POSITIONAL  → expiry 90 days  (median of '1-3 months')\n"
                     "  LONG TERM   → expiry 270 days (median of '3-12 months')\n"
                     "\n"
                     "Also drives the SL multiplier (SHORT 2.5×ATR, POSITIONAL 3.5×ATR,\n"
                     "LONG 5×ATR) and the 7% SHORT TERM SL cap. Frozen at log time."),
    "Risk Level": ("LOW=safest | VERY HIGH=speculative only",
                   "LOW: High score + low beta + low D/E + no pledge\n"
                   "MEDIUM: Acceptable | HIGH: Small/micro | VERY HIGH: Speculative"),
    # ── v15.5: Institutional risk-parity (volatility-adjusted) sizing ──────
    "Suggested Alloc %": ("v15.5: institutional risk-parity sizing",
                          "Suggested position size as % of total portfolio.\n"
                          "Formula: position_size = risk_budget / |SL_pct|\n"
                          "  • risk_budget default = 1.0% (lose ≤1% portfolio if SL fires)\n"
                          "  • × cap-category multiplier (LARGE 1.0, MID 1.0,\n"
                          "    SMALL 0.85, MICRO 0.70) — illiquidity premium\n"
                          "  • Hard sector exposure cap at 30% (SEBI-RIA norm), counted\n"
                          "    from the allocations logged with the open positions\n"
                          "    (v17.21) — a pick's own open position is left out, and\n"
                          "    Gold picks are re-sized at log time so same-day picks\n"
                          "    in one sector share the headroom\n"
                          "  • Safety clamps: [1%, 15%] — a full sector still gets the\n"
                          "    1% minimum\n"
                          "  • A stock already held shows its logged allocation\n"
                          "EXAMPLES (1% risk budget):\n"
                          "  LARGE Bank, SL=-6%  → 1%/6%=16.7% → clamped to 15.0%\n"
                          "  LARGE IT,   SL=-8%  → 1%/8%=12.5%\n"
                          "  MID Auto,   SL=-10% → 1%/10%=10.0%\n"
                          "  SMALL Real, SL=-15% → 1%/15%×0.85=5.7%\n"
                          "  MICRO Chem, SL=-15% → 1%/15%×0.70=4.7%\n"
                          "INVARIANT: every position contributes ~1% portfolio risk\n"
                          "regardless of stock volatility. This is what Bridgewater,\n"
                          "Winton, and SEBI-RIA portfolio managers actually do."),
    "Sizing Rationale": ("v15.5: human-readable breakdown of allocation math",
                         "Step-by-step rationale for the Suggested Alloc %:\n"
                         "  'Risk parity: 1.0% / X% = Y%'\n"
                         "      → base risk-parity calculation\n"
                         "  'LARGE×1.0' or 'SMALL×0.85' or 'MICRO×0.70'\n"
                         "      → cap-category multiplier applied\n"
                         "  'sector cap: A% used, B% headroom'\n"
                         "      → 30% sector exposure cap forced a tighter size\n"
                         "  'clamped to Y%'\n"
                         "      → safety clamp (above 15% or below 1%) fired\n"
                         "  'Held since YYYY-MM-DD — tracked levels · …'\n"
                         "      → already an open position; logged sizing shown\n"
                         "  'Previous pick (YYYY-MM-DD) closed in this run: …'\n"
                         "      → its position closed today (Target / stop /\n"
                         "        expiry); today's levels shown; it is logged\n"
                         "        again on the next run if it still qualifies\n"
                         "If SL is unavailable (rare), shows 'Fallback: 3.0%'."),
    "R:R Ratio": ("Reward ÷ risk — set by the regime multiplier",
                  "R:R = (Target − Entry mid) / (Entry mid − SL).\n"
                  "The Target is a fixed multiple of the stop distance (1.3×\n"
                  "calm · 1.5× normal · 1.8× volatile), so R:R sits close to that\n"
                  "multiple. Measured from the entry-range midpoint rather than\n"
                  "CMP, so it can read slightly lower or higher.\n"
                  "It describes the trade plan, not stock quality."),

    # ── Narrative / AI ──────────────────────────────────────────────────────
    "Key Catalyst": ("Primary near-term growth driver",
                     "Product launch, order win, policy tailwind, expansion."),
    "News Sentiment": ("POSITIVE = tailwind | NEGATIVE = headwind",
                       "AI-analysed sentiment from recent company news.\n"
                       "Sentiment score impact:\n"
                       "  POSITIVE: Favourable → +4 (score +0.4)\n"
                       "  NEUTRAL: No news movement → 0\n"
                       "  NEGATIVE: Headwinds → −5 (score −0.5)\n"
                       "— = headlines were not read today (LLM not available), or not\n"
                       "looked at: beyond the first 100 stocks only those that can\n"
                       "still become a Gold pick are read."),
    "Primary Risk": ("Biggest downside risk", "Always read before investing."),
    "SEBI Flags": ("NONE = clean | Any flag = investigate first",
                   "Any flag = investigate before buying."),
    "View Analysis Summary": ("AI analyst note (150–250 words, company LLM)",
                              "Business quality, ratios, risks, catalysts, verdict rationale.\n"
                              "Generated for Gold picks and open positions only; cached per day."),

    # ── Alert Log specific ──────────────────────────────────────────────────
    "Date": ("Date alert was generated", "Trading day of the alert."),
    "Time (IST)": ("Time pipeline ran",
                   "Typically 05:00–05:30 IST on trading days."),
    'Alert Type': ('Type of signal that fired',
        "📤 BUY LEFT REPORT: a BUY of the day before that is not among today's\n"
        '   stocks. It was not analysed today; this is not a sell signal.\n'
        '🔁 NO LONGER A BUY: analysed today and rated differently.\n'
        '🔔 SPIKE FIRED: momentum trigger(s) lit up today.\n'
        '⭐ EARLY MOVER DETECTED: early-entry score ≥ 70.\n'
        '⬇ SCORE DEGRADED: the score fell ≥ 3 points since it was last rated.\n'
        '⚠ LOW SCORE: below 30 without a fresh drop.'),
    "Trigger Detail": ("Full details of the alert",
                       "Shows all signals fired and current score context."),
    'Prev Score': ('The score when the stock was last rated',
        'Not always yesterday: a stock comes and goes from the stocks analysed\n'
        'ones. Trigger Detail names the day.'),
    'Against Nifty 50 (pp)': ('Average change minus the Nifty 50 over the same days',
        'Above 0 = better than simply holding the index.'),
    'Against All Rated (pp)': ('Average change minus that of all stocks rated on the same day',
        'Above 0 = the rating picked better stocks than the list as a whole.\n'
        'This is the fairest test: the market is the same for both.'),
    'Avg Change %': ('Average price change over the 20 trading days',
        'Close to close, without costs. Splits and bonuses are adjusted.'),
    'Higher Afterwards %': ('Share of stocks that were higher 20 trading days later',
        'Compare with "All rated stocks" of the same days, not with 50%.'),
    'Ratings Checked': ('Ratings that are 20 trading days old or older',
        'One stock on one day counts once. Below 30 the row says "too few".'),
    "New Score": ("Today's composite score",
                  "Rising = improving | Falling = deteriorating."),
    "Score Δ": ("Score change vs yesterday | +ve = improving",
                "+ve: Getting stronger | −ve: Getting weaker."),
    "Action Required": ("What to do with this stock today",
                        "CONSIDER ENTRY: only for stocks on today's Gold sheet (v17.26.1).\n"
                        "MONITOR FOR ENTRY: rated BUY, but not a Gold pick today.\n"
                        "MONITOR ONLY — DEEP VALUE: BUY with that label; not recommended (v17.24).\n"
                        "MONITOR ONLY — FAIR VALUE TOO HIGH: BUY with MoS above 40% (v17.25).\n"
                        "STRONG STOCK — WAIT FOR PULLBACK: OVERVALUED verdict.\n"
                        "VOLUME ALERT — INVESTIGATE: vol spike ≥ 3× avg.\n"
                        "EARLY MOVER — WATCH: early_entry ≥ 70, not rated BUY.\n"
                        "SCORE IMPROVING — WATCH (Δ ≥ +3) /\n"
                        "SCORE DECLINING — CAUTION (Δ ≤ −3).\n"
                        "REVIEW FOR EXIT: Score < 30.\n"
                        "MONITOR CLOSELY: default."),

    # Session 19: reference-only entries (not actual Excel column headers).
    # These don't get hover tooltips attached to any cell, but they DO show up
    # as reference cards on the 📖 Tooltip Reference sheet, giving the user
    # a quick-reference card for concepts that the Glossary also documents.
    # Keeping Glossary + Tooltip Reference sheet in sync matters — both are
    # discovery surfaces for the same knowledge.
    "Gold-Tier Filter": (
        "Market-regime gate + 15 conditions for the Gold – Early Movers sheet",
        "Regime gate first: no Gold picks when the Nifty is more than 2%\n"
        "below its 20-day SMA (data missing → gate stays open).\n"
        "Then ALL 15 conditions must be true:\n"
        "1. Verdict = BUY (not WATCHLIST).\n"
        "2. Composite Score ≥ 70.\n"
        "3. 15% ≤ MoS ≤ 40% (v17.25; was 100%. Stocks above 40% did\n"
        "   worse on past prices: 26% against 33% won).\n"
        "4. RSI ≤ 70 (not already overbought).\n"
        "5. BS Health Flag ≠ ALERT.\n"
        "6. Pledge % ≤ 10 (clean capital structure).\n"
        "7. Not spike-suppressed (anti-trigger guard clear).\n"
        "8. Altman Z ≥ 1.8 or missing (not in distress zone).\n"
        "9. Earn Quality ≠ LOW (no accounting concern).\n"
        "10. Int Coverage ≥ 1.5× or missing (can service interest).\n"
        "11. ROE ≥ 10% or missing.\n"
        "12. PEG ≤ 8, missing or ≤ 0.\n"
        "13. 3-day price momentum (ROC) ≥ 0.\n"
        "14. Sector cycle OK (weak sectors pass only with a positive 4-week move).\n"
        "15. Quick Pick label is not plain DEEP VALUE (v17.24).\n"
        "Storm Score ≥ 5 left in v17.26: it kept out stocks that did no worse.\n"
        "Missing forensic data passes gates 8–12 so small caps without\n"
        "forensic feeds aren't unfairly excluded. Daily count varies 0–10."),
    "CFV Safety Cap": (
        "Composite Fair Value capped at 3× CMP",
        "CFV is capped at 3× Current Market Price as a safety net, which\n"
        "means MoS never exceeds approximately 200%. Prevents any single\n"
        "model misbehaving (e.g., DCF on a low-beta stock with tiny\n"
        "terminal-value denominator) from distorting the composite.\n\n"
        "If you see MoS near 200%, treat it as 'deeply undervalued by\n"
        "model — verify inputs' rather than a guaranteed bargain."),
    # Session 27: Removed duplicate "M1 DCF Safety Cap" entry. Its content
    # (4× CMP cap + WACC 10% floor) is already documented in the main
    # "M1: DCF FV (₹)" entry above (added in Session 26). A separate entry
    # created a confusing duplicate row in the Tooltip Reference sheet
    # (rows 24 & 25 both showed M1-related info).
    # ────────────────────────────────────────────────────────────────────
    # v14.0: PERFORMANCE SHEET column tooltips (cell-hover variants)
    # ────────────────────────────────────────────────────────────────────
    "TOTAL TRACKED": ("All Gold picks made since the date in the sheet's title",
                       "Includes open and closed picks. Earlier picks stay in the\n"
                       "database and are not counted here.\n"
                       "First-appearance rule: a stock is logged once when it FIRST appears\n"
                       "in Gold; re-appearances on subsequent days are skipped UNTIL the\n"
                       "original recommendation closes (Target hit, stop or trailing\n"
                       "stop hit, or horizon expiry)."),
    "CLOSED": ("Picks where outcome is final",
                "Sum of T1_HIT + T2_HIT + T3_HIT + SL_HIT + TRAIL_SL +\n"
                "EXPIRED. These are recommendations the tracker has finalised\n"
                "— no further updates are made to closed rows. Hit/SL/Expiry\n"
                "% are computed against this denominator, not Total Tracked.\n"
                "TRAIL_SL (trailing-stop exits) count as closed but are NOT\n"
                "counted in the SL-rate — they are successful risk control,\n"
                "not stop-loss failures."),
    "OPEN": ("Picks still being monitored",
             "Recommendations still inside their horizon window (SHORT 30 /\n"
             "POSITIONAL 90 / LONG 270 days) with no Target or stop hit yet.\n"
             "The tracker re-walks these every\n"
             "day to catch new events. Open positions appear in the bottom table\n"
             "with running P&L and max runup/drawdown."),
    "HIT RATE (T1+)": ("% of closed picks reaching at least T1",
                        "(T1_HIT + T2_HIT + T3_HIT) / CLOSED × 100. The fraction of closed\n"
                        "picks where the price reached at least the first target. Higher = the\n"
                        "system's BUY conviction picks turn out to be correct.\n"
                        "Heuristics for interpretation:\n"
                        "  ≥60% : strong predictive value\n"
                        "  40–60%: useful but mixed\n"
                        "  <40% : weak — review filter logic\n"
                        "Wait for ≥30 closed picks before drawing conclusions."),
    "SL RATE": ("% of closed picks hitting ORIGINAL stop loss",
                 "SL_HIT / CLOSED × 100. The fraction where price broke down\n"
                 "through the ORIGINAL stop loss before any target hit (a real\n"
                 "loss — the trade thesis failed). Lower is better. Stops are\n"
                 "volatility-based (4.5–15% below entry) and position size keeps\n"
                 "portfolio risk per trade at about 1%; an SL rate of 25-35%\n"
                 "is normal even for a healthy strategy. >50% suggests entries\n"
                 "are too late (chasing momentum) or SL too tight.\n"
                 "v16.5: TRAIL_SL (trailing-stop break-even/profit exits) are\n"
                 "EXCLUDED from this rate — they are not thesis failures."),
    "AVG DAYS → TARGET": ("Mean days from recommendation to Target hit",
                          "Counts the same rows as the TARGET HIT tile (T1_HIT\n"
                          "plus any older T2_HIT/T3_HIT rows).\n"
                          "How quickly winners reached the Target. Lower = faster\n"
                          "win realisation. If AVG=20, plan to hold ~3 weeks; if\n"
                          "AVG=60, expect 2 months of patience. Mean only — a few\n"
                          "slow winners can pull it up."),
    "AVG DAYS → T1": ("Older name for AVG DAYS → TARGET",
                       "How quickly winners reached the Target (stored as T1). Lower = faster\n"
                       "win realization. Useful for setting realistic expectations:\n"
                       "if AVG=20, plan to hold positions ~3 weeks; if AVG=60,\n"
                       "expect 2 months of patience. Median may differ from mean\n"
                       "for skewed distributions — currently we report mean only."),
    "AVG DAYS → SL": ("Mean days from recommendation to SL break",
                       "How long, on average, losing trades take to hit stop. Short\n"
                       "AVG (e.g., <10 days) suggests entries on weak setups; longer\n"
                       "AVG (>30 days) suggests gradual drift after entry."),
    "Max Runup %": ("Best gain reached since the recommendation was logged",
                    "Highest (high − CMP at Rec) / CMP at Rec × 100 observed since\n"
                    "the recommendation was logged.\n"
                    "  • OPEN rows: running max as of the last tracker run\n"
                    "    (still unrealized — may grow further).\n"
                    "  • CLOSED rows: the peak BEFORE the close event fired.\n"
                    "    Useful to spot 'left money on the table' situations\n"
                    "    where SL fired AFTER a +20% runup."),
    "Max DD %": ("Worst loss reached since the recommendation was logged",
                  "Lowest (low − CMP at Rec) / CMP at Rec × 100 observed. Negative\n"
                  "value (e.g., -8.5%). For SL_HIT rows, this matches the SL distance.\n"
                  "For T1+/T2+/T3+ winners, a deep DD before the win is informative —\n"
                  "the system held conviction through a drawdown."),
    "Hit Rate": ("Group hit rate within breakdown table",
                  "T1+_Hits / Group_Total × 100 for the row's group (Score band /\n"
                  "Archetype / Sector). Color coded:\n"
                  "  green ≥60% — strong group\n"
                  "  amber 40-60% — mixed\n"
                  "  red <40% — weak group, candidate for filter tightening"),
    "Days Held": ("Calendar days since recommendation_date",
                   "For OPEN positions only. Computed as (today - Rec Date).\n"
                   "When this reaches the horizon-specific expiry, the tracker\n"
                   "moves the row to EXPIRED on the next run (v14.1+):\n"
                   "  SHORT TERM  → expiry at 30 days\n"
                   "  POSITIONAL  → expiry at 90 days\n"
                   "  LONG TERM   → expiry at 270 days"),
    # ── v17.7 SHADOW EXIT COMPARISON (Performance sheet) ────────────────────
    "Real Outcome": ("The ACTUAL outcome under live exit logic",
                     "What really happened to this pick — SL_HIT, T1_HIT,\n"
                     "TRAIL_SL, etc. This is unchanged and authoritative."),
    "Real P&L %": ("Real result of the closed pick, before costs",
                   "The same figure as P&L % in CLOSED POSITIONS.\n"
                   "— while the pick is still open."),
    "Shadow Outcome": ("What a regime-aware trailing stop WOULD have done",
                       "Observational only. A Chandelier stop (peak − N × ATR,\n"
                       "N 2.5/3.0/3.5 by horizon, ±10% by volatility regime)\n"
                       "that ratchets up behind the price, never below the\n"
                       "original stop, armed from the first day. It keeps\n"
                       "walking after the live trade closes, to its own end:\n"
                       "TRAIL_SL (trail above the original stop), SL_HIT\n"
                       "(original stop) or EXPIRED (horizon end, last close).\n"
                       "Never affects the real outcome."),
    "Shadow P&L %": ("P&L the shadow trailing stop would have locked in",
                     "If this beats Real P&L on round-trip losses, the\n"
                     "ratcheting stop is protecting gains the frozen stop\n"
                     "gave back. Wait for ~15-20 closed picks before trusting\n"
                     "the pattern."),
    "Difference": ("Shadow P&L minus Real P&L, in percentage points",
                   "Positive (green) = shadow would have done better.\n"
                   "Negative (red) = shadow cut a winner short. Only shown\n"
                   "when BOTH real and shadow have closed (the shadow can\n"
                   "close weeks after the live trade)."),
    "Cur. Shadow Stop": ("Shadow stop in force — max(original stop, trail)",
                         "For open positions: watch this climb as the stock\n"
                         "rises. It only moves UP, never down — the Chandelier\n"
                         "ratchet. Shows how the stop would protect gains in\n"
                         "real time, before any position closes."),
    "Archetype": ("Quick Pick label at recommendation time",
                   "The Quick Pick assigned the day this stock was added to Gold.\n"
                   "Frozen at log time — even if today's score/EE would change the\n"
                   "label, this column shows the original archetype.\n"
                   "Lets you measure whether (e.g.) DEEP VALUE EARLY MOVER picks\n"
                   "actually outperform DEEP VALUE — the diagnostic 'BY QUICK PICK\n"
                   "ARCHETYPE' table aggregates on this column."),
    # ────────────────────────────────────────────────────────────────────
    # v14.1: Horizon-aware expiry + reappearance tracking column tooltips
    # (Note: 'Time Horizon' tooltip above was upgraded with v14.1 expiry-mapping
    # info — single canonical entry, no separate 'Horizon' duplicate needed)
    # ────────────────────────────────────────────────────────────────────
    "Days Left": ("Calendar days remaining until hard expiry",
                   "expiry_days minus days_held. When this hits 0 with no SL/T1/T2/T3\n"
                   "event, the next tracker run buckets the row as EXPIRED at the\n"
                   "exact horizon-derived cutoff (HARD CUTOFF — no grace period).\n"
                   "When ≤14, the row is highlighted in pale yellow with a ⚠ flag\n"
                   "to surface positions you may want to manually exit before\n"
                   "the tracker forces EXPIRED."),
    "Re-app": ("Times this stock re-appeared in Gold while OPEN",
                "Count of subsequent Gold-sheet appearances by the same symbol\n"
                "while the original recommendation is still being tracked.\n"
                "First-appearance rule keeps targets frozen — re-appearances\n"
                "do NOT update entry/SL/T1/T2/T3 (preserves measurement integrity\n"
                "by not letting later optimism rescue earlier calls). The counter\n"
                "exists for visibility: a high count means 'the system kept saying\n"
                "buy this — N times' which is a stronger conviction signal than\n"
                "a single appearance.\n"
                "\n"
                "Idempotent within a calendar day: same-day re-runs of the\n"
                "pipeline don't double-count."),
    "AVG MISSED RUNUP": ("Avg max gain reached before EXPIRED",
                          "Average of max_runup_pct across all EXPIRED rows.\n"
                          "Diagnostic question: how much money did we 'leave on\n"
                          "the table' by expiring positions before they hit T1?\n"
                          "\n"
                          "Reading guide:\n"
                          "  >15% — targets too far OR expiry too early.\n"
                          "         Stocks rallied during tracking but failed to\n"
                          "         reach T1 within the horizon window.\n"
                          "         Investigate top offenders manually.\n"
                          "  5-15% — typical noise, no immediate concern.\n"
                          "  <5%  — expiry was the right call (truly sideways)."),
    "PEAK MISSED RUNUP": ("Single highest runup before EXPIRED",
                           "Worst single case of money left on the table — the\n"
                           "expired row that came closest to a win without hitting.\n"
                           "Useful as a sanity check: if peak is 50%+ but the\n"
                           "stock still expired, dig into that stock specifically."),
    "EXPIRED w/ ≥10% RUNUP": ("Count of expired rows that still rallied 10%+",
                               "Stocks that crossed +10% runup but didn't hit T1\n"
                               "before expiry. Numerator/denominator format (e.g.\n"
                               "'8/30' = 8 out of 30 expired). High ratio = system\n"
                               "is identifying winners but missing on timing."),
    "BY TIME HORIZON": ("Hit rate breakdown per Horizon class",
                         "Diagnostic table answering: 'Are SHORT TERM picks\n"
                         "actually winning in their stated 30-day window? Are\n"
                         "LONG TERM picks really earning their 270 days of\n"
                         "patience?' Compare hit rates across horizon classes:\n"
                         "if SHORT TERM has lower hit rate than POSITIONAL\n"
                         "despite being stricter (high spike count required),\n"
                         "the SHORT TERM trigger may need recalibration."),
    "Avg P&L %": ("Average result per pick, before trading costs",
                  "Closed picks: exit price against entry. Open picks: latest\n"
                  "close against entry."),
    "After Costs %": ("Result after trading costs",
                      "P&L minus 0.25 % for a completed buy and sell: taxes, stamp\n"
                      "duty, exchange fees, depository charge. Price slippage is\n"
                      "not in it."),
    "Won After Costs": ("Share of picks above zero after trading costs",
                        "This is the success rate that matters for your money."),
    "Avg R After Costs": ("Average result after costs, in units of the risk taken",
                          "R = result ÷ distance from entry to the original stop.\n"
                          "−1 R = stopped out at the stop; +1.5 R = a Target 1.5×\n"
                          "the stop distance away. Above 0 = the rules make money."),
    "Nifty Same Days %": ("Nifty 50 change between the same two dates",
                          "From the close of the pick day to the exit (or the latest\n"
                          "close), averaged over the picks."),
    "Better Than Nifty": ("Result after costs minus the Nifty 50",
                          "Above 0 = the picks earned more than holding the index\n"
                          "over the same days. In percentage points."),
    "Nifty %": ("Nifty 50 change while this pick was held",
                "From the close of the pick day to the exit date. '—' when the\n"
                "Nifty history could not be loaded."),
    "BY RULE VERSION": ("Hit rate per version of the Gold / trade-plan rules",
                        "Each pick is stamped with the rule version that\n"
                        "produced it (v17.21+; earlier picks = 'before v17.21').\n"
                        "A rule change bumps the version instead of resetting\n"
                        "the tracker, so old and new rules are compared here.\n"
                        "Wait for ~30 closed picks per version."),
    # ────────────────────────────────────────────────────────────────────
    # v14.4: SL/T1/T2/T3 columns in OPEN POSITIONS
    # Each cell shows "₹price (±X.X%)" — distance is from current_price
    # (not entry), so it updates dynamically as the tracker refreshes price.
    # The SL cell shows the ORIGINAL stop (gold_recommendations.stop_loss, frozen
    # at log time); the trailing level is shown in the separate Trailing column.
    # (v17.19: earlier text claimed MAX(original, trailing) — the cell never did.)
    # ────────────────────────────────────────────────────────────────────
    "AI Card": ("Narrative card for this held position (v17.10.1)",
                "Generated by the company LLM from the tracker row (entry, SL,\n"
                "Target, P&L, days held). Held stocks usually rotate out of the\n"
                "today's list, so the card lives here rather than on the dashboard.\n"
                "Framed as hold / trim / exit guidance, not a fresh buy thesis."),
    "Insider (news)": ("Promoter/insider BUY or SELL stated in recent headlines (v17.11)",
                       "Extracted by the company LLM ONLY when a headline explicitly\n"
                       "reports insider/promoter buying or selling. A BUY here upgrades\n"
                       "insider_buy_alert (additive: never overrides a real SAST YES).\n"
                       "NONE = no such headline. No figures are ever inferred.\n"
                       "— = headlines were not read today (LLM not available), or not\n"
                       "looked at: beyond the first 100 stocks only those that can\n"
                       "still become a Gold pick are read."),
    "Bulk Deal": ("Bulk/block deal reported in headlines (v17.11)",
                  "BUY / SELL only when a headline names a bulk or block deal.\n"
                  "Supplements the NSE bulk-deal feed, which is often blocked\n"
                  "for cloud runners.\n"
                  "— = headlines were not read today (LLM not available), or not\n"
                       "looked at: beyond the first 100 stocks only those that can\n"
                       "still become a Gold pick are read."),
    "Reg Flag": ("SEBI / RBI / court / auditor action stated in headlines (v17.11)",
                 "YES only when a headline explicitly reports regulatory or\n"
                 "legal action, an auditor resignation, or a fraud probe.\n"
                 "A hard fact worth reading before acting on any BUY.\n"
                 "— = headlines were not read today (LLM not available), or not\n"
                       "looked at: beyond the first 100 stocks only those that can\n"
                       "still become a Gold pick are read."),
    "Target": ("Single price target (v17.8.1) = regime × SL",
               "1.3× SL in a calm regime, 1.5× normal, 1.8× volatile.\n"
               "Fair-value and the old +10% cap were removed. T2/T3 hidden."),
    "SL": ("Original stop-loss, frozen at recommendation time",
            "Format: ₹price (distance%). Distance is from CURRENT price.\n"
            "This cell is the ORIGINAL stop; it does not move. Once a\n"
            "trailing stop is active (see the Trailing column), the stop the\n"
            "tracker actually uses is the higher of the two.\n"
            "Trailing SL ratchets up as the peak gain crosses thresholds:\n"
            "  Peak ≥ +25% → trailing SL = entry + 12%\n"
            "  Peak ≥ +20% → trailing SL = entry + 9%\n"
            "  Peak ≥ +15% → trailing SL = entry + 5%\n"
            "  Peak ≥ +12% AND ≥ 10 days held → break-even (entry price)\n"
            "  Otherwise → no trailing SL (original SL still protects)\n"
            "Once activated, trailing SL never moves down. Original SL preserved\n"
            "in original_stop_loss column for audit. Red = downside risk.\n"
            "The break-even trigger is deliberately late (+12% and 10 days):\n"
            "earlier triggers closed small pops flat (KOVAI-class)."),
    "T1": ("Internal name of the Target level (T2/T3 are dormant)",
            "The sheets show one Target column; the database stores it as t1.\n"
            "Target % = regime multiplier (1.3 / 1.5 / 1.8) × SL %, from CMP\n"
            "at recommendation time. T2/T3 are kept only as spacing multiples\n"
            "(T1 × 1.35, T2 × 1.35) so older rows and the schema stay intact."),
    # ────────────────────────────────────────────────────────────────────
    # v14.5: CLOSED POSITIONS columns
    # ────────────────────────────────────────────────────────────────────
    "Outcome": ("How this position closed",
                "One of: T1_HIT = Target reached (T2_HIT / T3_HIT can appear\n"
                "only on rows closed before v17.21 that could not be restated), SL_HIT\n"
                "(original stop loss breached — a real loss), TRAIL_SL\n"
                "(trailing stop hit after a favourable run — break-even or\n"
                "locked profit, NOT a loss), EXPIRED (no event within the\n"
                "horizon window). Colour-coded: green = targets, red =\n"
                "SL_HIT, blue = TRAIL_SL, amber = EXPIRED."),
    "Outcome Date": ("Calendar date when the closing event fired",
                     "For T1_HIT, this is the day the stock high crossed\n"
                     "the Target. For SL_HIT / TRAIL_SL, the day the stock\n"
                     "low touched the (original or trailing) stop. For EXPIRED,\n"
                     "the date = recommendation_date + expiry_days."),
    "Days to Outcome": ("Calendar days between recommendation and closing event",
                        "Lower is faster. Target hits often resolve in 10-30 days.\n"
                        "SL_HITs are usually fast (5-15 days) — meaningful info:\n"
                        "if SL_HIT averages slower than T1_HIT, the stop is\n"
                        "well-calibrated. TRAIL_SL exits\n"
                        "vary — they follow a favourable run then a pullback."),
    "Entry CMP": ("Closing price the day this stock was first recommended (frozen)",
                  "Same value as 'CMP at Rec' (just a shorter column name used\n"
                  "on the CLOSED POSITIONS table).\n"
                  "Frozen at log time — never updated even on re-appearance.\n"
                  "This is the reference price the realised P&L is computed from:\n"
                  "  Realised P&L % = (Outcome Price - Entry CMP) / Entry CMP × 100."),
    "Outcome Price": ("Price the exit would have filled at (CLOSED rows only)",
                      "  • T1_HIT: the Target — or the day's OPEN when the stock\n"
                      "    gapped up above the Target.\n"
                      "  • SL_HIT: the original stop — or the day's OPEN when the\n"
                      "    stock gapped down below it (the loss can exceed the SL %).\n"
                      "  • TRAIL_SL: the trailing stop (or a lower open on a gap)\n"
                      "    after a favourable run — break-even or locked profit.\n"
                      "  • For EXPIRED: the daily close on the expiry date (no\n"
                      "    SL/T event fired within the horizon window).\n"
                      "Realised P&L % = (Outcome Price - CMP at Rec) / CMP at Rec × 100."),
    "Max Drawdown %": ("Worst loss reached since the recommendation was logged",
                       "Running min of (low - CMP at Rec) / CMP at Rec × 100 as the\n"
                       "tracker walks daily prices forward.\n"
                       "  • OPEN rows: lowest dip seen so far (still recoverable).\n"
                       "  • CLOSED rows: worst pain endured BEFORE the close event.\n"
                       "For T-HIT outcomes, this shows how much drawdown you'd\n"
                       "have endured before winning — useful for sizing future\n"
                       "positions. -10% drawdown to win T1 is very different\n"
                       "from -2% drawdown to win T1."),
    # ────────────────────────────────────────────────────────────────────
    # v15.5: Performance sheet OPEN POSITIONS column tooltips
    # The 18 OPEN columns are: Symbol, Rec Date, Time Horizon, Days Held,
    # Days Left, Re-app, CMP at Rec, Current Price, P&L %, Max Runup %,
    # SL, Target, Score, ⚠, Trailing, Regime (+ later: alloc, archetype, AI Card)
    # Most are already covered above; this block fills the gaps so all 18
    # have hoverable tooltips.
    # ────────────────────────────────────────────────────────────────────
    "Rec Date": ("Calendar date this stock was first logged to gold_recommendations",
                  "Frozen at log time — never updated even on re-appearance.\n"
                  "Format: YYYY-MM-DD. Days Held = today - Rec Date.\n"
                  "The horizon expiry window (SHORT 30 / POSITIONAL 90 /\n"
                  "LONG 270 days) is measured from this date."),
    "Re-app": ("Re-appearances in Gold sheet since first recommendation",
                "Number of subsequent pipeline runs where this stock re-qualified\n"
                "for Gold while the original recommendation is still open. A high\n"
                "Re-app count (e.g., 5+) means the system keeps flagging this\n"
                "stock as a continued opportunity — additional conviction signal."),
    "CMP at Rec": ("Closing price on the day this stock was first recommended",
                    "Frozen at log time — used as the reference entry price for\n"
                    "all P&L / Max Runup / Max Drawdown calculations. Even if you\n"
                    "actually entered at a slightly different price, the system's\n"
                    "tracking metrics are anchored to this benchmark."),
    "Current Price": ("Latest closing price as of the most recent pipeline run",
                      "Updated daily by the tracker. Compared against SL/T1/T2/T3\n"
                      "levels to detect events. Note: the Performance sheet uses\n"
                      "end-of-bar prices (no intraday checks) for no-lookahead\n"
                      "discipline — today's bar is fully formed before evaluation."),
    "P&L %": ("Return on this position — unrealized for OPEN rows, realised for CLOSED rows",
              "Formula: (price - CMP at Rec) / CMP at Rec × 100\n"
              "  • OPEN rows: price = Current Price (latest close).\n"
              "    Positive = winning trade in progress. Negative = losing\n"
              "    position still being monitored. The tracker's trailing\n"
              "    stop works off the PEAK gain, not this value (+5% lock at\n"
              "    +15%, +9% at +20%, +12% at +25%, break-even at +12% after\n"
              "    10 days held).\n"
              "  • CLOSED rows: price = Outcome Price (level where the\n"
              "    closing event fired). This is the FINAL realised return.\n"
              "Color: green if ≥ +5%, amber if 0 to +5%, red if negative."),
    "Score": ("Score at log time (frozen — does not refresh)",
              "The composite v15.x score (0-100) computed at the moment this\n"
              "stock was first recommended. NOT updated as the position ages.\n"
              "Useful for post-hoc analysis: did high-score picks (≥75) outperform\n"
              "moderate-score picks (60-75)? Phase 3 backtest analysis uses this\n"
              "to bucket performance."),
    "⚠": ("Approaching-expiry warning flag",
          "v14.1: Shows ⚠ when Days Left ≤ 14, indicating this position is\n"
          "within 2 weeks of forced expiry (becomes EXPIRED outcome on next run\n"
          "if no SL/T event fires before then).\n"
          "Use this column as a quick scan for 'positions needing attention' —\n"
          "either review your conviction (still believe in T1?) or consider\n"
          "manual exit if you've decided to give up."),
    "Trailing": ("Current trailing-SL state",
                 "Shows the trailing-stop level locked in so far:\n"
                 "  '—' = not active yet (peak < +12%, or < +15% in the first 10 days)\n"
                 "  'BE locked' = peak ≥ +12% and ≥ 10 days held → stop at entry\n"
                 "  '+5% locked' = peak gain ≥ +15%, SL ratcheted to entry+5%\n"
                 "  '+9% locked' = peak gain ≥ +20%, SL ratcheted to entry+9%\n"
                 "  '+12% locked' = peak gain ≥ +25%, SL ratcheted to entry+12%\n"
                 "Effective SL = MAX(original_sl, trailing_sl). Trailing SL\n"
                 "never moves down once activated — only ratchets up. Logic\n"
                 "uses no-lookahead discipline: today's high cannot tighten\n"
                 "today's stop and trip it on today's low. A trailing-stop\n"
                 "exit is recorded as TRAIL_SL (not SL_HIT) — it's risk\n"
                 "control, not a thesis failure."),
    "Regime": ("Volatility regime classified at recommendation time (v15.0)",
               "v15.0 audit field. Compares current 14-day ATR to 252-day\n"
               "baseline ATR (your 1-year volatility average):\n"
               "  HIGH = current ≥ 1.20× baseline → SL widened 10% at log time\n"
               "  LOW  = current ≤ 0.80× baseline → SL tightened 10% at log time\n"
               "  NEUTRAL = within the band → no adjustment\n"
               "Useful for post-hoc analysis: did HIGH-regime picks suffer\n"
               "worse outcomes? Frozen at log time, so the audit stays clean."),

    # ── v17.3 CONTINUATION AUDIT (Performance sheet) ────────────────────────
    # These cover the "what happened after T1?" section. The framing that
    # matters: continuation is OBSERVATIONAL. The position was already sold
    # at T1 — none of these numbers are realised profit or loss. They exist
    # to answer whether T1 is set in the right place.
    "T1 Hit Date": ("Day the position closed at T1",
                    "The bar on which daily high first reached T1.\n"
                    "Continuation tracking starts the NEXT trading day.\n"
                    "This is a real, booked exit — everything after it is\n"
                    "hypothetical and does not affect P&L or hit rate."),
    "Runway": ("Days from T1 hit to original expiry",
               "expiry_date − t1_hit_date, in calendar days.\n"
               "Expiry-anchored: each position gets exactly the window its\n"
               "own recommendation promised. A T1 on day 5 of 90 leaves an\n"
               "85-day runway; a T1 on day 24 of 30 leaves 6.\n"
               "Short runway + no T2 is NOT evidence T1 was too tight —\n"
               "there simply wasn't time left to run."),
    "T2 Reached": ("Did price reach T2 after the T1 exit?",
                   "Y = daily high touched T2 before expiry, with the number\n"
                   "of days after T1 that it took. N = never got there.\n"
                   "The live walk exits at the Target (T1) and, since v17.21,\n"
                   "never at T2/T3 — so this audit is the only place that\n"
                   "measures how far the stock ran after the Target exit."),
    "T3 Reached": ("Did price reach T3 after the T1 exit?",
                   "Same mechanic as T2 Reached, measured against T3.\n"
                   "Expect this to stay low — T3 is the stretch target and\n"
                   "most positions expire before approaching it."),
    "Peak vs T1": ("Best price after T1, as % above the T1 exit",
                   "How far the stock ran once you were already out.\n"
                   "Consistently high (>15%) means T1 is exiting too early\n"
                   "and targets should widen. Near zero means T1 is landing\n"
                   "close to the actual top — a well-placed exit."),
    "Trough vs T1": ("Worst price after T1, as % below the T1 exit",
                     "The drawdown you avoided by exiting at T1.\n"
                     "Deep troughs are a POSITIVE signal about T1 placement:\n"
                     "they show the exit caught a genuine top."),
    "Broke Old SL": ("Did price fall through the original stop-loss after T1?",
                     "1 = at some point before expiry the stock traded at or\n"
                     "below the stop-loss set at recommendation time.\n"
                     "You lost nothing — you were already out at T1. This is\n"
                     "the stat that separates 'T1 was a good exit' from\n"
                     "'T1 was lucky timing on a stock about to reverse'.\n"
                     "Can be 1 alongside T2 Reached = Y: a stock may dip\n"
                     "below the old SL and still rally to T2 before expiry."),
    "Continuation Status": ("TRACKING = runway still open · COMPLETE = past expiry",
                            "TRACKING: today is on or before expiry_date, so\n"
                            "the row is re-walked every run and its numbers\n"
                            "can still change.\n"
                            "COMPLETE: expiry has passed. Peak, trough and\n"
                            "final price are frozen and will not move again."),
    "T2 Reach Rate": ("% of T1 exits that later reached T2",
                      "Measured over the full continuation sample, not just\n"
                      "completed rows. The headline diagnostic: a high rate\n"
                      "means T1 is systematically leaving profit on the table."),
    "T3 Reach Rate": ("% of T1 exits that later reached T3",
                      "Companion to T2 Reach Rate against the stretch target.\n"
                      "Low single digits is normal and not a problem."),
    "Avg Peak After T1": ("Mean best-price gain above T1 across all rows",
                          "The single number that says whether T1 is placed\n"
                          "well. Floor is the measured +3.2pp average intra-bar\n"
                          "overshoot — the walk starts the day AFTER T1, so it\n"
                          "can only find more upside than that, never less."),
    "Broke SL After T1": ("Count of positions that reversed through the old SL",
                          "High count = T1 exits are catching tops before real\n"
                          "reversals, which is exactly what you want.\n"
                          "Low count alongside a high T2 Reach Rate = targets\n"
                          "are too tight and should be widened."),

    # ── v17.4 grouping keys on CLOSED / OPEN POSITIONS ──────────────────────
    "Score Band": ("Composite-score bucket this pick falls in",
                   "The same bucket used by the BY COMPOSITE SCORE BAND\n"
                   "breakdown above, from the identical _bucket_score()\n"
                   "helper — the row and the breakdown can never disagree.\n"
                   "Surfaced per row so you can see WHICH positions sit in\n"
                   "each band, and filter or pivot on it directly in Excel\n"
                   "(a raw score float cannot be pivoted usefully).\n"
                   "Historically the 70-79 band outperformed 80-89, which\n"
                   "suggests composite score measures QUALITY, not TIMING."),
    "Archetype": ("Quick Pick label assigned at recommendation time",
                  "The same grouping used by the BY QUICK PICK ARCHETYPE\n"
                  "breakdown. Frozen at log time, so re-classification of\n"
                  "the stock later never rewrites the audit trail.\n"
                  "Shows '—' for picks logged without a label."),

    # ── v17.5 BEARISH-REGIME RESILIENCE WATCHLIST (Gold sheet) ──────────────
    # Reference log only. None of these are tracked positions.
    "Stock 3d%": ("Stock's trailing 3-trading-day % return",
                  "Same 3d_roc the Gold momentum gate uses. Compared against\n"
                  "the Nifty's 3-day return to measure relative strength."),
    "Nifty 3d%": ("Nifty 50's trailing 3-trading-day % return",
                  "The market benchmark this stock is measured against.\n"
                  "Negative here + positive Stock 3d% = bucking the trend."),
    "Rel Strength": ("Stock 3d% minus Nifty 3d% — the core signal",
                     "How far the stock is outperforming a falling market.\n"
                     "+4.0pp means it rose 2.4% while the Nifty fell 1.6%.\n"
                     "A high composite score alone can't show this — a stock\n"
                     "can score 90 and still be bleeding with the market.\n"
                     "Only positive-rel-strength stocks appear here."),
    "Streak": ("Qualifying bearish days in the last 5 seen",
               "How many of the recent bearish days the stock beat the\n"
               "Nifty. Persistence is the signal — 5 of 5 is real\n"
               "accumulation, 2 of 5 is a one-off pop. A day the stock was\n"
               "not among the analysed ones counts as a miss (v17.26.2).\n"
               "Resets nothing: it just counts. When the regime flips,\n"
               "the high-streak names are your priority-watch queue."),
    "First Added": ("First day this stock ever entered the watchlist",
                    "Audit anchor — never changes across re-qualifications.\n"
                    "Answers 'when did this name start holding up?'"),
    "Last Seen": ("Most recent bearish day it re-qualified",
                  "Resets the 30-day retention clock. The row auto-expires\n"
                  "30 days after this date if it never qualifies again.\n"
                  "Freshness signal: how current is this resilience?"),
}


# ════════════════════════════════════════════════════════════════════════════
# GROUP-HEADER TOOLTIPS (section-level, above data-column tips)
# ════════════════════════════════════════════════════════════════════════════
# Hover over the merged section headers in Full Dashboard row 3 and Gold
# sheet row 4 (IDENTITY / SCORES / FAIR VALUE / PROFITABILITY / etc.) and
# explain what the whole section is about. Complementary to per-column tips.

GROUP_TIPS: Dict[str, Tuple[str, str]] = {
    "IDENTITY": ("Who the stock is",
                 "Symbol, company name, sector, exchange, cap category.\n"
                 "Identifies the stock and its segment — not scored."),
    "SCORES": ("Core conviction scores — read this first",
               "Verdict • Composite /100 • Early Entry /100 • Spike /6 • Storm /10.\n"
               "Summarises the whole analysis in one strip.\n"
               "v10.9: Composite /100 includes forensic quality adjustment\n"
               "(Altman Z, Earn Quality, ND/EBITDA, Int Coverage) capped at\n"
               "+8 bonus / −10 penalty. See 'Score /100' cell tooltip for\n"
               "specific thresholds."),
    "PRICE & MARKET": ("Current price, volume, liquidity, volatility",
                       "CMP, Day Chg, 52W range, volume spike, delivery %, beta.\n"
                       "What the market is doing with this stock TODAY."),
    "PRICE": ("Current market price",
              "CMP — most recent close. Compare against FAIR VALUE columns."),
    "WEEKLY CHANGE %": ("Multi-window returns — momentum direction",
                        "2/4/6/8-week returns. 2W>4W = accelerating (bullish).\n"
                        "All positive + rising = sustained uptrend."),
    "FAIR VALUE": ("What the stock SHOULD be worth",
                   "Composite Fair Value (CFV) from 7 models + Margin of Safety (MoS %).\n"
                   "Individual models: M1 DCF (30%), M2 Graham (15%), M3 PE (20%),\n"
                   "M4 PB (15%), M5 EV/EBITDA (10%), M6 DDM (5%), M7 PEG (5%).\n"
                   "CMP < CFV → undervalued (buying opportunity)."),
    "VALUATION": ("Traditional valuation ratios",
                  "P/E, Earnings Yield, P/CF, PEG, P/B, P/S, EV/EBITDA.\n"
                  "Lower = cheaper. Compare against sector medians.\n"
                  "v10.16 (Option B): valuation ratios show '—' when raw\n"
                  "value ≥ 500 (PEG ≥ 50) — these values come from near-zero\n"
                  "denominators (EPS, book value, EBITDA) where the ratio\n"
                  "is arithmetic noise, not a real 'expensive' signal.\n"
                  "Pre-v10.16 showed a capped 1000/100 which users could\n"
                  "misread as 'valued at 1000× earnings' (AMAGI raw PE was\n"
                  "1,981 — meaningless). Scoring: clamped values (pe_num ≥\n"
                  "500) are now NEUTRAL in fundamental_score derivation —\n"
                  "no penalty for 'unknown'. Real expensive stocks (PE 60-\n"
                  "499) still get the −8 penalty. DB still persists clamped\n"
                  "numeric (500 max) for hygiene; display layer converts to\n"
                  "'—'. Every plausible premium-growth valuation fits inside\n"
                  "the thresholds."),
    "PROFITABILITY": ("How well the business makes money",
                      "ROE, ROCE, ROA, Gross/EBITDA/Net margins, quarterly NPM trend.\n"
                      "Higher + improving = higher fundamental score.\n"
                      "v10.15: NPM quarterly columns capped at ±500% (tiny-revenue\n"
                      "distortion — EMAMIREAL hit −845% on a tiny-rev quarter).\n"
                      "v12.6: NPM quarterly columns relabelled to NPM Q (latest)\n"
                      "/ Q-1 / Q-2 (chronological clarity; was Q1/Q2/Q3).\n"
                      "ROE/ROA stored as floats (were strings pre-v10.15 —\n"
                      "broke Excel sort/filter on those columns)."),
    "GROWTH": ("Revenue & earnings trajectory",
               "1-year & 3-year CAGRs, YoY growth, last quarter absolute numbers.\n"
               "PAT growing faster than revenue = operating leverage.\n"
               "Rev YoY % / PAT YoY % compare the latest quarter with the same\n"
               "quarter a year before; Rev / PAT CAGR 1Y % compare full\n"
               "financial years, so the two can differ. All growth fields capped at ±500% to filter\n"
               "tiny-base yfinance noise on micro-caps."),
    "FIN HEALTH": ("Balance sheet safety",
                   "D/E, ND/EBITDA, int coverage, liquidity ratios, cash, debt,\n"
                   "FCF, CCC days, dividend yield. Strong here = survives downturns.\n"
                   "v10.15: CCC Days capped at ±500. When revenue < ₹0.1 Cr,\n"
                   "CCC computation is skipped (EMAMIREAL was showing 16,821\n"
                   "days = 46 years — arithmetic noise on tiny denominators)."),
    "CAP ALLOC": ("How management deploys cash",
                  "Dividend yield, payout ratio, capex/revenue ratio.\n"
                  "Low capex + high FCF = asset-light compounder."),
    "SHAREHOLDING": ("Who owns the stock — and how that's changing",
                     "Promoter %, pledge %, FII %, DII %, public float + QoQ deltas.\n"
                     "Rising institutional ownership = conviction signal.\n"
                     "v10.15 honest-display model: Pledge % and DII % show '—'\n"
                     "when 0 because free-tier can't populate them reliably\n"
                     "(pledge needs BSE filings, DII needs NSE API that's\n"
                     "blocked on cloud IPs). Pro QoQ Δ shows '—' when no real\n"
                     "delta computable — was showing 0 for 83/86 stocks\n"
                     "indistinguishably pre-v10.15."),
    "QUALITY SCORES": ("Forensic & accounting-quality checks",
                       "Piotroski F-Score, Altman Z, Beneish M, earnings quality.\n"
                       "Red flags here trigger the anti-trigger guard."),
    "PIPELINE / OB": ("Forward revenue visibility",
                      "Order book ratio, pipeline visibility, L1 contract wins/value,\n"
                      "new market entry. Relevant for infra / defence / engineering."),
    "EARLY DETECTION": ("Signals firing NOW — catch stocks before consensus",
                        "Early Signals list, Smart Money flow, Sector Stage.\n"
                        "Stage 2 + signals firing = classic accumulation zone."),
    "TECHNICAL": ("Chart & momentum indicators",
                  "SMA 200, Supertrend, ADX, RSI, MACD, Stoch %K, MFI, OBV, VWAP,\n"
                  "chart pattern. Confirms entry timing for a qualifying BUY."),
    "BALANCE SHEET": ("Balance sheet health flag",
                      "HEALTHY / WATCH / ALERT status + explanatory note.\n"
                      "ALERT suppresses spike signals and penalises safety score."),
    "TRADE PLAN": ("Actionable entry / stop / targets",
                   "Entry range, Stop Loss, Target 1/2/3, Time Horizon, Risk Level.\n"
                   "Only act when CMP is inside the entry range — don't chase."),
    "NEWS & RISK": ("Narrative context for the trade",
                    "Key catalyst, news sentiment, primary risk, SEBI flags.\n"
                    "Read before entering — catches things the numbers miss."),
    "NEWS": ("Sentiment + risk summary",
             "Key catalyst, news sentiment, primary risk."),
    "ANALYSIS SUMMARY": ("Full AI-written investor memo",
                         "150–250-word note from the company LLM covering quality,\n"
                         "ratios, risks, catalysts, and verdict rationale.\n"
                         "Gold sheet only (open positions: Performance → AI Card)."),
    "KEY METRICS": ("Essential ratios for gold-tier candidates",
                    "P/E, PEG, ROE, D/E, PAT YoY, Piotroski F.\n"
                    "Quick-glance fundamentals for early-mover candidates."),
}


# ════════════════════════════════════════════════════════════════════════════
# CONTEXT-APPROPRIATE ICONS PER METRIC FAMILY
# ════════════════════════════════════════════════════════════════════════════
_ICON_FAMILIES = {
    "🎯": {"Verdict", "Quick Pick", "Score /100", "Early Entry /100", "Spike Score /6", "Spike /6",
           "Storm Score /10", "Storm /10", "Action Required",
           "Gold-Tier Filter",
           # v17.4: grouping keys on CLOSED / OPEN POSITIONS
           "Score Band", "Archetype"},
    "💰": {"CFV (₹)", "FV Low (₹)", "FV High (₹)", "MoS %", "MoS Label",
           "P/E TTM", "P/E", "Earn Yield %",
           "P/CF", "PEG Ratio", "PEG", "P/B", "P/S", "EV/EBITDA",
           "Div Yield %", "Payout Ratio %",
           "M1: DCF FV (₹)", "M2: Graham FV (₹)", "M3: PE FV (₹)",
           "M4: PB FV (₹)", "M5: EV FV (₹)", "M6: DDM FV (₹)", "M7: PEG FV (₹)",
           "CFV Safety Cap"},
    "📈": {"CMP (₹)", "Day Chg %", "52W High (₹)", "52W Low (₹)",
           "Chg% [2-Weekly]", "Chg% [4-Weekly]", "Chg% [6-Weekly]", "Chg% [8-Weekly]",
           "Chg% [2-Wk]", "Chg% [4-Wk]", "Chg% [6-Wk]", "Chg% [8-Wk]"},
    "📊": {"SMA 200", "Supertrend", "ADX", "RSI (14)", "MACD Signal",
           "Stoch %K", "MFI", "OBV Signal", "Above VWAP", "Chart Pattern", "Pattern",
           "Vol Spike (×50D)", "Delivery %", "Beta"},
    "🏛": {"Promoter %", "Pro QoQ Δ", "FII %", "FII QoQ Δ", "DII %", "DII QoQ Δ",
           "Public Float %", "Smart Money"},
    "🛡": {"D/E Ratio", "D/E", "ND/EBITDA", "Int Coverage", "Current Ratio",
           "Quick Ratio", "Cash (₹Cr)", "Total Debt (₹Cr)", "FCF (₹Cr)",
           "FCF Yield %", "CCC Days", "Pledge %", "Pledge Direction",
           "BS Health Flag", "BS Health Note", "Altman Z", "Piotroski F /9", "Data Check"},
    "⚠": {"Beneish M", "Primary Risk", "SEBI Flags", "Risk Level", "Earn Quality"},
    "🚀": {"Rev CAGR 1Y %", "Rev CAGR 3Y %", "PAT CAGR 1Y %", "PAT CAGR 3Y %",
           "EBITDA CAGR 1Y %", "Rev YoY %", "PAT YoY %", "Margin Expansion",
           "Latest Qtr Rev (₹Cr)", "Latest Qtr PAT (₹Cr)", "Latest Qtr EBITDA (₹Cr)", "Results Up To",
           "Gross Mgn %", "EBITDA Mgn %", "NPM %", "NPM Q (latest) %", "NPM Q-1 %", "NPM Q-2 %",
           "ROE %", "ROCE %", "ROA %", "Early Signals", "Sector Stage",
           "OB/Bill Ratio", "Pipeline Vis", "L1 Wins 90D", "L1 Est (₹Cr)",
           "New Mkt Entry", "Capex / Rev %", "Key Catalyst"},
    "🎚": {"Entry Range (₹)", "Stop Loss (₹)", "Target (₹)",
           "Time Horizon", "R:R Ratio",
           "Support 1 (₹)", "Support 2 (₹)", "Resist 1 (₹)", "Resist 2 (₹)",
           "Risk Level",
           # v15.5: institutional risk-parity sizing
           "Suggested Alloc %", "Sizing Rationale",
           # v17.3: continuation audit — all of these describe behaviour
           # relative to the trade levels (T1/T2/T3/SL), so they belong in
           # the trade-levels family rather than the generic 💡 fallback.
           "T1 Hit Date", "Runway", "T2 Reached", "T3 Reached",
           "Peak vs T1", "Trough vs T1", "Broke Old SL",
           "Continuation Status", "T2 Reach Rate", "T3 Reach Rate",
           "Avg Peak After T1", "Broke SL After T1"},
    "🏷": {"Symbol", "Company Name", "Company", "Sector", "Exchange",
           "Cap Category", "Date", "Time (IST)", "Alert Type", "Trigger Detail",
           "Prev Score", "New Score", "Score Δ", "BSE Code", "Ratings Checked",
           "Higher Afterwards %", "Avg Change %", "Against All Rated (pp)", "Against Nifty 50 (pp)",
           "IDENTITY"},
    "📰": {"News Sentiment", "View Analysis Summary",
           "NEWS", "NEWS & RISK", "ANALYSIS SUMMARY"},
}

# Group-name → icon family mapping (supplements _ICON_MAP above for section tips)
_GROUP_ICON_EXTRA = {
    "SCORES":          "🎯",
    "PRICE & MARKET":  "📈",
    "PRICE":           "📈",
    "WEEKLY CHANGE %": "📈",
    "FAIR VALUE":      "💰",
    "VALUATION":       "💰",
    "PROFITABILITY":   "🚀",
    "GROWTH":          "🚀",
    "KEY METRICS":     "🚀",
    "FIN HEALTH":      "🛡",
    "BALANCE SHEET":   "🛡",
    "CAP ALLOC":       "🛡",
    "SHAREHOLDING":    "🏛",
    "QUALITY SCORES":  "⚠",
    "PIPELINE / OB":   "🚀",
    "EARLY DETECTION": "🚀",
    "TECHNICAL":       "📊",
    "TRADE PLAN":      "🎚",
}

_ICON_MAP: Dict[str, str] = {}
for icon, headers in _ICON_FAMILIES.items():
    for h in headers:
        _ICON_MAP[h] = icon


# ════════════════════════════════════════════════════════════════════════════
# COLOR ACCENTS PER FAMILY
# ════════════════════════════════════════════════════════════════════════════
_FAMILY_COLORS = {
    "🎯": ("B45309", "FEF3C7"),
    "💰": ("065F46", "D1FAE5"),
    "📈": ("1D4ED8", "DBEAFE"),
    "📊": ("6366F1", "EEF2FF"),
    "🏛": ("7C3AED", "EDE9FE"),
    "🛡": ("0F766E", "CCFBF1"),
    "⚠": ("B91C1C", "FEE2E2"),
    "🚀": ("DB2777", "FCE7F3"),
    "🎚": ("0891B2", "CFFAFE"),
    "🏷": ("475569", "F1F5F9"),
    "📰": ("92400E", "FED7AA"),
    "💡": ("64748B", "F8FAFC"),
}


def _icon(header: str) -> str:
    # Session 17: check _ICON_MAP (per-column) first, then group-name extras,
    # then fall back to the neutral 💡 glyph. This way section-header tips
    # render with a family-appropriate icon (💰 for FAIR VALUE, 🛡 for FIN
    # HEALTH, 📊 for TECHNICAL, etc.) instead of the generic bulb.
    if header in _ICON_MAP:
        return _ICON_MAP[header]
    if header in _GROUP_ICON_EXTRA:
        return _GROUP_ICON_EXTRA[header]
    return "💡"


# ════════════════════════════════════════════════════════════════════════════
# TIER 1 — POLISHED HOVER TEXT
# ════════════════════════════════════════════════════════════════════════════
_DIVIDER = "━" * 28


def _bulletise_line(line: str) -> list:
    line = line.strip()
    if not line:
        return []
    if "|" in line:
        parts = [p.strip() for p in line.split("|") if p.strip()]
        return [f"  › {p}" for p in parts]
    return [f"  {line}"]


def format_tooltip(header: str, short: str, full: str) -> str:
    """Render the polished Tier-1 hover text for a single header."""
    icon = _icon(header)
    short_lines = _bulletise_line(short) or [f"  {short.strip()}"]

    full_lines = []
    for raw in full.split("\n"):
        full_lines.extend(_bulletise_line(raw))

    body_parts = [f"{icon}  {header.upper()}", _DIVIDER, "QUICK READ", *short_lines]
    if full_lines:
        body_parts += ["", "DETAIL", *full_lines]
    body_parts += [_DIVIDER, "NSE/BSE Analyser · hover cue"]
    return "\n".join(body_parts)


# ════════════════════════════════════════════════════════════════════════════
# TIER 1+2 — APPLY TO WORKSHEET HEADERS
# ════════════════════════════════════════════════════════════════════════════
_CUE = " ⓘ"


def _comment(text: str, width: int = 420, height: int = None) -> Comment:
    c = Comment(text, "NSE/BSE Analyser")
    line_count = text.count("\n") + 1
    c.width = width
    # v10.12: height is now per-tooltip dynamic. Pre-v10.12 this was hardcoded
    # to max(260, min(18*lines+40, 380)) which forced a 260px floor onto every
    # tooltip — short ones (2-3 lines like Stop Loss) ended up with massive
    # empty vertical space. Now:
    #   - if caller passed an explicit height, honour it
    #   - otherwise compute: max(85, min(17*lines+36, 380))
    # The actual on-screen box is set by excel_generator._patch_tooltip_vml()
    # which uses the same formula per-shape from comments{N}.xml text.
    if height is not None:
        c.height = height
    else:
        c.height = max(85, min(17 * line_count + 36, 380))
    return c


def apply_tooltips(
    ws,
    header_row: int,
    col_headers: Iterable[str],
    *,
    add_cue: bool = True,
    ref_anchors: Optional[Dict[str, int]] = None,
    ref_sheet_name: str = "📖 Tooltip Reference",
) -> None:
    """Attach polished tooltips + ⓘ cue + optional ref-link to every header
    cell that has an entry in TIPS. Headers without entries are skipped (no
    error — keeps backward compatibility with legacy _apply_col_tips behavior).
    """
    for ci, h in enumerate(col_headers, 1):
        if h not in TIPS:
            continue
        short, full = TIPS[h]
        cell = ws.cell(header_row, ci)

        # Tier 1: polished hover
        cell.comment = _comment(format_tooltip(h, short, full))

        # Tier 2: visible ⓘ cue on header text
        if add_cue and isinstance(cell.value, str) and not cell.value.endswith(_CUE):
            cell.value = f"{cell.value}{_CUE}"

        # Tier 3: hyperlink to reference row
        if ref_anchors and h in ref_anchors:
            cell.hyperlink = f"#'{ref_sheet_name}'!A{ref_anchors[h]}"


# ════════════════════════════════════════════════════════════════════════════
# TIER 3 — REFERENCE SHEET BUILDER
# ════════════════════════════════════════════════════════════════════════════

def _fill(hex_): return PatternFill("solid", fgColor=hex_)
def _font(bold=False, color="1F2937", size=10, italic=False):
    return Font(name="Segoe UI", bold=bold, color=color, size=size, italic=italic)
def _thin(color="D1D5DB"):
    s = Side(style="thin", color=color)
    return Border(left=s, right=s, top=s, bottom=s)


_FAMILY_ORDER = ["🎯", "💰", "📈", "📊", "🚀", "🛡", "🏛", "⚠", "🎚", "🏷", "📰", "💡"]
_FAMILY_LABEL = {
    "🎯": "Verdicts & Composite Scores",
    "💰": "Valuation & Fair Value",
    "📈": "Price & Momentum",
    "📊": "Technical Indicators",
    "🚀": "Growth & Margins",
    "🛡": "Balance Sheet & Safety",
    "🏛": "Ownership & Institutional",
    "⚠": "Risk & Forensics",
    "🎚": "Trade Plan",
    "🏷": "Identity & Metadata",
    "📰": "Narrative & Sentiment",
    "💡": "Other",
}


def build_reference_sheet(wb, sheet_name: str = "📖 Tooltip Reference") -> Dict[str, int]:
    """Create the rich Tooltip Reference sheet. Returns {header -> row}
    mapping so callers can pass it as ref_anchors to apply_tooltips()."""
    if sheet_name in wb.sheetnames:
        del wb[sheet_name]
    ws = wb.create_sheet(sheet_name)
    ws.sheet_properties.tabColor = "475569"
    ws.sheet_view.showGridLines = False

    for i, w in enumerate([3, 34, 78, 14], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # Title banner
    ws.merge_cells("A1:D1")
    t = ws.cell(1, 1, "TOOLTIP REFERENCE  ·  Full explanations for every analyser metric")
    t.fill = _fill("1E3A8A"); t.font = _font(True, "FFFFFF", 13)
    t.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 34

    # Sub-instructions
    ws.merge_cells("A2:D2")
    s = ws.cell(2, 1,
                "Every column header in the dashboard is explained here. "
                "Click the ⓘ on any header to jump straight to its card.")
    s.fill = _fill("F1F5F9"); s.font = _font(False, "334155", 9, italic=True)
    s.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 28

    by_family: Dict[str, list] = {k: [] for k in _FAMILY_ORDER}
    for h in TIPS.keys():
        fam = _icon(h)
        by_family.setdefault(fam, []).append(h)

    anchors: Dict[str, int] = {}
    row = 4

    for fam in _FAMILY_ORDER:
        headers = sorted(by_family.get(fam, []))
        if not headers:
            continue
        accent, pale = _FAMILY_COLORS[fam]

        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
        c = ws.cell(row, 1, f"  {fam}   {_FAMILY_LABEL[fam]}  ({len(headers)} metric{'s' if len(headers) != 1 else ''})")
        c.fill = _fill(accent); c.font = _font(True, "FFFFFF", 12)
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row].height = 28
        row += 1

        for h in headers:
            short, full = TIPS[h]
            anchors[h] = row

            lbl = ws.cell(row, 2, h)
            lbl.fill = _fill(pale); lbl.font = _font(True, accent, 11)
            lbl.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True, indent=1)
            lbl.border = _thin(accent)

            body = f"{short}\n\n{full}" if full else short
            ws.merge_cells(start_row=row, start_column=3, end_row=row, end_column=3)
            cnt = ws.cell(row, 3, body)
            cnt.fill = _fill("FFFFFF"); cnt.font = _font(False, "1F2937", 10)
            cnt.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True, indent=1)
            cnt.border = _thin()

            nav = ws.cell(row, 4, "↑ top")
            nav.fill = _fill("FFFFFF"); nav.font = _font(False, accent, 9, italic=True)
            nav.alignment = Alignment(horizontal="center", vertical="top")
            nav.border = _thin()
            nav.hyperlink = f"#'{sheet_name}'!A1"

            line_count = body.count("\n") + max(1, len(body) // 80)
            ws.row_dimensions[row].height = max(38, min(18 * line_count + 10, 180))
            row += 1

        row += 1

    ws.freeze_panes = "A4"
    return anchors


# ════════════════════════════════════════════════════════════════════════════
# GROUP-HEADER TOOLTIP APPLICATION
# ════════════════════════════════════════════════════════════════════════════

def apply_group_tooltips(ws, header_row: int,
                          groups) -> None:
    """Attach a hover tooltip to each group (section) header.

    `groups` is an iterable of (start_col, name, color, span) tuples —
    same shape as FULL_GROUPS / GOLD_GROUPS in excel_generator. The tooltip
    is placed on the FIRST cell of each merged group (where the label lives).

    Session 17: added so section headers (IDENTITY, SCORES, FAIR VALUE, etc.)
    hover with an explanation of what the whole section covers. Complementary
    to per-column tooltips — the group tip is an orientation aid when scanning
    left-to-right across the wide dashboard.

    Session 28: also append the visible ⓘ cue to the section label so users
    know the section header is hoverable (matches per-column behaviour).
    """
    for sc, nm, _color, _span in groups:
        if nm not in GROUP_TIPS:
            continue
        short, full = GROUP_TIPS[nm]
        cell = ws.cell(header_row, sc)
        cell.comment = _comment(format_tooltip(nm, short, full),
                                 width=340, height=200)
        # Append the ⓘ cue (matches apply_tooltips behaviour for columns)
        if isinstance(cell.value, str) and not cell.value.endswith(_CUE):
            cell.value = f"{cell.value}{_CUE}"