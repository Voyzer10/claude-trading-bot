# Nifty / Bank Nifty delta-hedged straddle (variance risk premium) v1: pre-registration

**Owner:** Ansh, 21 Dec 2026, after a delta-hedging explainer ("hnn bana do").

**Status:**
- Paper research only.
- Written and committed **before any straddle P&L was computed on real data**.
- Code: `ml_data/research/india_vrp_v1.py`. Every report prints the config hash.

**The idea.** A delta-hedged option position has almost no direction risk. What is left depends on one
comparison: how much the market actually moves (**realised volatility**) against how much the option price assumed
(**implied volatility**).
- An option seller who hedges the delta earns when realised < implied, and loses when realised > implied.
- GEX v1 found that NIFTY's next-day range is about 25% larger on short-gamma days than on long-gamma days. So GEX
  carries volatility information, which a straddle can trade and a futures trade cannot.

## Data

- **Options:** the NSE F&O bhavcopy (`ml_data.pipeline.nse_fo_bhavcopy`), NIFTY / BANKNIFTY index options, one end-of-
  day price per contract. The price is the settle, or the close when there is no settle.
- **Underlying:** the Kite 15:25-bar index close. The hedge is in the future; the future and the spot move together
  within a day.
- **GEX regime:** exactly as in `india_gex_v1`. It is computed from day t's bhavcopy and known at t's close.
- **Dev test years:** 2016–2023. **2024–2025 are sealed** until a dev PASS. **2026+ is never used.**

## The position (per symbol, entered at day t's close, closed at the next session's close)

### Which contracts

- **Expiry:** the nearest one that is after the next session (so the contracts are still alive at exit), and at
  most 45 days away.
- **Strike (ATM):** the strike nearest to S_t that has both a call and a put priced on day t and on the next
  session.

### Delta

- Implied volatility of each leg: by bisection, as in `india_gex_v1` (r = 6.5%).
- Δ_call = N(d1), Δ_put = N(d1) − 1, from each leg's own implied volatility. h = Δ_call + Δ_put.

### The P&L of a short straddle, in index points per unit

(C_t + P_t) − (C_t+1 + P_t+1) + h × (S_t+1 − S_t)

This sells one call and one put and buys h units of the future. A long straddle is the exact opposite.

### Return

The P&L / S_t, in bp of the underlying's notional.

## Costs (today's NSE charges, per unit; lot NIFTY 65, BANKNIFTY 30)

### Options, each leg, sold and bought back once

- STT 0.15% of the premium on the sell side.
- Exchange transaction charge 0.03503% of the premium on each side.
- SEBI ₹10 per crore.
- Stamp duty 0.003% of the premium on the buy side.
- Brokerage ₹20 per order.
- GST 18% on brokerage, exchange charge and SEBI fee.
- Slippage on each side: max(0.3% of the option price, 0.5 point for NIFTY / 1.0 point for BANKNIFTY).

### Hedge

|h| units of the future, one v1 futures round trip (about 6.9 bp of their notional).

### Stress

Cost ×2 is reported.

## Tests (no parameter chosen on data)

| # | Test | When | Side |
|---|---|---|---|
| 1 | `sell_all` | every day | short straddle, delta-hedged |
| 2 | `sell_long_gamma` | days whose GEX regime at t is long gamma | short straddle, delta-hedged |
| 3 | `buy_short_gamma` | days whose GEX regime at t is short gamma | long straddle, delta-hedged |

## Daily return and pass rule

- **Daily return:** (sum of the day's net bp over the two symbols) / 2. A day without a position counts as 0.
- **A PASS needs all of these over 2016–2023:**
  - mean > 0
  - **t > 3.0**
  - ≥ 6 of 8 years positive
  - **max drawdown of the cumulative daily return ≤ 1/3 of the total net return** (option selling must not live
    off rare huge losses)
- **Reported:**
  - no-cost and cost ×2 rows
  - **worst day**, worst 5 days and the max drawdown, by year
  - average implied daily move vs the next session's actual move (the variance premium itself)
  - win rate
- **After a PASS:** **one** confirm on 2024–25 (`--mode confirm`). It refuses to run without a dev PASS of the same
  config hash.
- **On a FAIL:** there is no retuning on these years.

## What this does not cover

- One-day holds with a daily re-hedge; no intraday hedging.
- End-of-day prices: real fills at the close can be worse.
- **Margin.** Selling options needs a large margin; returns here are on the underlying's notional, not on margin.
