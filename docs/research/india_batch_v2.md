# Nifty 50 / Bank Nifty batch v2 (five ideas, one run): pre-registration

Owner: Ansh, 18 Dec 2026 ("tum strategy banao, hum local pe backtest karenge"). This is paper research only. It
was written and committed **before any of these five rules was run on the data**. Code:
`ml_data/research/india_batch_v2.py`. Every report prints the config hash.

**One idea did not come in blind.** India v1 showed that fading the 09:15→13:00 move on expiry days lost about
18 bp gross (`expiry_fade`). The `expiry_cont` rule below is the mirror image, so it is not an independent
discovery, and the stricter bar is meant to account for that. The other four ideas were not looked at on this
data.

## Data (same as v1)

- **Intraday:** Kite NIFTY 50 / NIFTY BANK index spot 5-minute bars, 2015-01-09 to 2025-12-31. Futures are proxied
  by spot.
- **Sessions:** a session has ≥ 70 of the 75 slots.
- **Daily close:** the close of the 15:25 bar. The roll jumps in the continuous futures file would distort the
  daily rules, so it is not used.
- **India VIX** was not downloaded, so idea 3 uses realised volatility instead of VIX.
- **Dev test years:** 2016–2023. Any parameter is chosen on the prior year only. If none is above 0, there are no
  trades that year.
- **2024–2025 are sealed** until a dev PASS. **2026+ is never used.**

## The five rules

| # | Strategy | Rule | Parameter (chosen on the prior year) |
|---|---|---|---|
| 1 | `expiry_cont` | On the symbol's expiry day (v1 calendar): m = 13:00 open / 09:15 open − 1. z = m / median \|m\| over the previous 60 sessions. If \|z\| ≥ k, **follow** m from the 13:00 open to the 15:20 open. | k ∈ {0.5, 1, 1.5} |
| 2 | `pre_holiday` | **Long** from the 09:20 open to the 15:20 open on the last session before a weekday market holiday (the next session is more than one weekday away). | none |
| 3 | `vol_regime` | m = 10:15 open / 09:15 open − 1, scaled to z as in rule 1. Realised volatility = standard deviation of the previous 20 daily close-to-close returns. It is **low** if it is ≤ the median of the previous 250 sessions. In a low regime, **follow** m; otherwise **fade** it. Trade only when \|z\| ≥ k, from the 10:15 open to the 15:20 open. | k ∈ {0.5, 1, 1.5} |
| 4 | `overnight` | **Long** from the 15:20 open to the next session's 09:20 open, every session. Skipped if the next session is more than 5 calendar days away. | none |
| 5 | `trend` | Daily. Position for day t+1 = **+1** if the close at t > SMA(L) of closes, else **−1**. Held day to day; the return is close(t+1) / close(t) − 1. | L ∈ {20, 50, 100} |

## Costs and carry

- **Round trip:** v1's current NSE index-futures cost (STT 0.05% sell, exchange, SEBI, stamp, ₹20 brokerage, GST,
  0.5 bp/side slippage), about 6.9 bp.
  - Rules 1–4 pay one round trip per trade.
  - `trend` pays half a round trip per unit of position change (a flip = one round trip) plus **one round trip a
    month for the roll** while a position is held.
- **Carry:** a long futures position loses the basis decay, about **6% a year** (cost of carry): 6%/365 per
  calendar day held. A short position earns it.
  - It applies to `overnight` and `trend` (the nights held).
  - It is ignored intraday.
- A stress row doubles cost and carry.

## Daily return and pass rule

- Daily return per strategy = (sum of that day's net returns over the two symbols) / 2. A day without a position
  counts as 0.
- Five ideas are judged together, so the bar is stricter than v1. Over 2016–2023, a PASS needs all three:
  - daily mean net > 0
  - **t > 3.0**
  - ≥ 6 of 8 years positive
- A PASS then needs **one** confirm run on 2024–25 (`--mode confirm`). The run refuses unless there is a dev PASS
  with the same config hash.

## Reported, not judged

- cost ×2
- no cost
- coin-flip side
- win rate, average win, average loss and profit factor (per trade; per position-day for `trend`)
- gross, cost and net per trade
- per symbol
- long vs short
- the chosen parameters by year

## On a FAIL

The batch ends. There is no retuning of these five rules on these years.
