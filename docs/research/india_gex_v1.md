# Nifty / Bank Nifty gamma exposure (GEX) v1: pre-registration

**Owner:** Ansh, 19 Dec 2026 ("footprints, gamma exposure, volume charts: what pro traders use").

**Status:**
- Paper research only.
- Written and committed **before any GEX number was computed on real data**.
- Code: `ml_data/research/india_gex_v1.py`. Every report prints the config hash.

**Idea.** Option dealers hedge their gamma.

- **Long gamma (positive GEX):** they sell rallies and buy dips. That damps moves: ranges are smaller and price is
  pinned.
- **Short gamma (negative GEX):** they chase the move. That amplifies it: ranges are larger and moves trend.

The question here: does yesterday's GEX of NIFTY / BANKNIFTY options tell us anything about today's intraday
behaviour, and is it worth trading after Indian futures costs?

## Data

- **Option data:** NSE F&O bhavcopy (`ml_data.pipeline.nse_fo_bhavcopy`), NIFTY / BANKNIFTY index options, one row
  per strike and expiry. Each row gives the close / settle price and the open interest.
- **Index close per day:** the Kite 15:25-bar close (the old bhavcopy format has no underlying price).
- **Intraday trades:** the Kite 5-minute index bars, as in v1.
- **Dev test years:** 2016–2023. 2015 is warm-up only.
- **2024–2025 are sealed** until a dev PASS. **2026+ is never used.**

## GEX per symbol and day (from that day's bhavcopy, used from the next session)

**Options kept:**
- expiry 1–45 calendar days ahead (the expiry day itself is dropped)
- strike within ±15% of the close
- open interest > 0
- price > 0 (the settle price, or the close if there is no settle)

**Calculation:**
1. **Implied volatility:** Black-Scholes, r = 6.5%, no dividend, T = (days to expiry) / 365. Solved by bisection on
   [1%, 300%]. Options whose price is outside the no-arbitrage bounds are dropped.
2. **Gamma:** Black-Scholes gamma at that volatility.
3. **Dealer convention** (the usual public one): dealers are long the calls and short the puts that customers hold.
4. **Net gamma share:**

   `gex_norm = (Σ_calls Γ·OI − Σ_puts Γ·OI) / (Σ_calls Γ·OI + Σ_puts Γ·OI)`, in [−1, +1].

   It has no units, so it is unaffected by lot-size changes or by the bhavcopy format change.

**Regime for day t+1:**
- The value is ranked among the previous 250 sessions' values (≥ 200 needed).
- Bottom third = **short gamma**, top third = **long gamma**, the rest = middle.

## Descriptive check (reported, not judged)

The following are reported for each regime, by year:
- the next session's high−low range
- |open → close|
- the 15:20 close-to-open drift

All three are measured in units of the median of the previous 60 sessions.

The idea predicts, for **short gamma vs long gamma**:
- range ratio > 1
- |move| ratio > 1

## Three trading tests (no parameter is chosen on data)

All tests enter and exit on the index's 5-minute bars. The exit is at the open of the 15:20 bar. At most one trade
per symbol and day.

| # | Test | Day filter (from the previous day's bhavcopy) | Rule |
|---|---|---|---|
| 1 | `orb_short_gamma` | short gamma | v1 `orb` with k = 0.25 (the opening range 09:15–09:30; the first close beyond it by 0.25 × the range, from 09:30 to 11:55, is followed from the next bar) |
| 2 | `trend_short_gamma` | short gamma | Move m = 11:15 open / 09:15 open − 1, scaled by the median \|m\| of the previous 60 sessions to z. If \|z\| ≥ 1, **follow** m from the 11:15 open. |
| 3 | `fade_long_gamma` | long gamma | Same m and z. If \|z\| ≥ 1, **fade** m from the 11:15 open. |

## Costs, daily return and the pass rule

- **Costs:** the v1 current NSE index-futures round trip, about 6.9 bp: STT 0.05% on the sell side, exchange fee,
  SEBI fee, stamp duty, ₹20 brokerage, GST and 0.5 bp slippage per side.
- **Daily return:** (sum of the day's net returns over the two symbols) / 2. A day without a trade counts as 0.
- **Pass, over 2016–2023:** all three of
  - mean > 0
  - **t > 3.0**
  - ≥ 6 of 8 years positive
- **Reported, not judged:**
  - no-cost and cost ×2 rows
  - a coin-flip side
  - the same rule on **all** days, so the GEX filter can be compared with no filter
  - gross / cost / net per trade, and the win rate
- **After a PASS:** run **one** confirm on 2024–25 (`--mode confirm`). It refuses to run without a dev PASS of the
  same config hash.
- **On a FAIL:** there is no retuning of the filter, the thresholds or the rules on these years.
