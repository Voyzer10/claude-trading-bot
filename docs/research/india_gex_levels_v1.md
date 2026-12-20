# Nifty / Bank Nifty GEX levels v1: call wall, put wall, gamma flip (pre-registration)

**Owner:** Ansh, 21 Dec 2026, after a GEX-levels explainer (QQQ: call wall, put wall, gamma flip).

**Status:** paper research only. Written and committed **before any level was computed on real data**. Code:
`ml_data/research/india_gex_levels_v1.py`. Every report prints the config hash.

**Question.** GEX v1 used one number per day (the net gamma share). Here, gamma is looked at strike by strike:
- Do the **call wall** (resistance?) and the **put wall** (support?) stop price more often than any other strike?
- Does trading on the **gamma flip** work after Indian futures costs?

## Data

- **Options:** NSE F&O bhavcopy, NIFTY / BANKNIFTY options. Only options with 1–45 days to expiry, strikes within
  ±15% of the close, OI > 0 and price > 0 (the same filter as `india_gex_v1`).
- **Prices:** Kite 5-minute index bars.
- **Timing:** day t's bhavcopy sets the levels for the **next** session.
- **Years:** dev 2016–2023. 2024–2025 are sealed until a dev PASS. 2026+ is never used.

## Levels from day t's bhavcopy (S = day t's close)

- **Per-strike gamma:** Γ·OI per option, with Γ from each option's implied volatility. The volatility comes from
  bisection with r = 6.5%, as in GEX v1.
  - Calls count +.
  - Puts count −.
  - All kept expiries are summed by strike.
- **Call wall** = the strike ≥ S with the largest call Γ·OI.
- **Put wall** = the strike ≤ S with the largest put Γ·OI.
- **Gamma flip:**
  - Net GEX is recomputed at test spot levels S′ = S × (1 + x), for x from −10% to +10% in 0.25% steps. Each option
    keeps its own implied volatility.
  - The flip is the S′ where net GEX changes sign. If there are several, the one nearest S is used. If there is
    none, there is no flip that day.

## Part 1: do walls stop price? (reported; the core check)

- **Session t+1, call wall:** count the strikes the day's high reached from below (open < strike ≤ high).
  - A strike **rejects** if the day closes below it.
  - Compare the rejection rate at the **call wall** with all other touched strikes **above the open** that day.
- **Put wall:** the mirror (low ≤ strike < open; rejects if the day closes above it).
- **Reported:**
  - rates, n, and the difference with a two-proportion z, by year and pooled
  - next-session range and |move|, open **below** vs **above** the flip (ratio, by year)

## Part 2: three trading tests (no parameter chosen on data)

| # | Test | Rule |
|---|---|---|
| 1 | `wall_fade` | **Wall touch:** the first 5-minute bar (09:30–14:30) that reaches the call wall from below (the day opened below it) or the put wall from above.<br>**Entry:** fade it at the wall (fill at the wall or the bar's open if beyond).<br>**Stop:** 0.3% beyond the fill. A bar touching the stop stops out, the entry bar included.<br>**Exit:** the open of the 15:20 bar.<br>One trade per symbol a day; the first wall touched wins. |
| 2 | `trend_below_flip` | **When:** days that open below the flip (short gamma).<br>**Signal:** m = 11:15 open / 09:15 open − 1, scaled by the median \|m\| of the previous 60 sessions.<br>**Trade:** if \|z\| ≥ 1, follow it from 11:15 to 15:20 (the GEX v1 rule). |
| 3 | `orb_below_flip` | v1 ORB (k = 0.25), only on days that open below the flip. |

## Costs, pass rule

- **Costs:** v1's current NSE futures round trip (about 6.9 bp). Daily return = (sum over the two symbols) / 2.
- **Pass, over 2016–2023:** mean > 0, **t > 3.0** and ≥ 6 of 8 years positive.
- **Reported alongside:**
  - no-cost, cost ×2 and coin-flip rows
  - the same rule without the level filter
  - win rate and stop rate
- **After a PASS:** one confirm on 2024–25 (`--mode confirm`). It refuses without a dev PASS of the same config hash.
  No retuning on a FAIL.
