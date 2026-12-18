# Nifty 50 / Bank Nifty intraday v1 (Kite 5-minute data): pre-registration

Owner: Ansh, 18 Dec 2026. This is a separate research track for Indian index F&O, which is legal for Indian residents.
It is paper research only; going live needs the README checklist. This document was written and committed
**before any result on the downloaded data was seen**. Code: `ml_data/research/india_index_v1.py`. Every report
prints the config hash.

## Data

- **Source:** Zerodha Kite historical API, downloaded 18 Dec 2026 with `ml_data.pipeline.kite_india` (24 files,
  verified).
- **Intraday:** index **spot** 5-minute bars of NIFTY 50 and NIFTY BANK, 2015-01-09 to 2025-12-31. Bars are labelled
  by their start time (09:15 … 15:25 IST).
  - Kite has no intraday data for expired futures, so **futures are proxied by spot**.
  - Within a day, the basis (futures − spot) barely moves, so a spot return is used as the futures return.
- **Day grid:** a session is a day with ≥ 70 of its 75 slots. Muhurat and other special or short sessions are
  dropped.
- **Dev test years:** 2016–2023. Each year's parameter is chosen on the prior year only (2015 picks 2016's).
- **2024–2025 are sealed** until a dev PASS. **2026+ was never downloaded.**

## Strategies

At most one trade per strategy, symbol and day. Entry is at the open of a 5-minute bar. Exit is at the open of the
**15:20** bar; there are no stops.

| Strategy | Rule | Chosen on the prior year |
|---|---|---|
| `orb` | Opening range = high and low of 09:15–09:30 (first 3 bars), width W. The first bar from 09:30 to 11:55 whose close is above H + k·W goes long; below L − k·W goes short. Entry at the next bar's open. | k ∈ {0, 0.25, 0.5} |
| `gap` | Gap = 09:15 open / previous session's 15:25 close − 1. z = gap / median \|gap\| over the previous 60 sessions (≥ 40 needed). If \|z\| ≥ k, trade at the 09:20 open: **fade** (against the gap) or **follow**. | mode ∈ {fade, follow} × k ∈ {1, 2, 3} |
| `expiry_fade` | Only on the symbol's weekly-expiry day (calendar below). Move m = 13:00 open / 09:15 open − 1. z = m / median \|m\| over the previous 60 sessions (all days). If \|z\| ≥ k, trade **against** the move (the pinning idea) at the 13:00 open. | k ∈ {0.5, 1, 1.5} |

**Choice rule:** for each test year, pick the parameter with the highest mean daily net return in the prior year. If
no parameter is above 0, there are **no trades that year**.

### Expiry calendar

If the scheduled day is a holiday, the expiry is the previous session.

- **NIFTY**
  - Before 2019-02-11: last Thursday of the month.
  - 2019-02-11 to 2025-08-31: every Thursday.
  - From 2025-09-01: every Tuesday.
- **BANKNIFTY**
  - Before 2016-05-23: last Thursday of the month.
  - 2016-05-23 to 2023-09-03: every Thursday.
  - 2023-09-04 to 2024-11-13: every Wednesday.
  - After that (weekly options ended): the monthly expiry.
    - Last Wednesday in Nov–Dec 2024.
    - Last Thursday from Jan to Aug 2025.
    - Last Tuesday from Sep 2025.
- The 2024–25 dates only matter for the sealed confirm years.

## Costs (current, Dec 2026: what a trade would pay now)

Round trip on one futures lot (NIFTY 65 units, BANKNIFTY 30), as a fraction of notional:

- **STT** 0.05% on the sell side (Budget 2026, from 1 Apr 2026).
- **Exchange transaction charge** 0.00173% each side.
- **SEBI fee** ₹10 per crore each side.
- **Stamp duty** 0.002% on the buy side.
- **Brokerage** ₹20 per order.
- **GST** 18% on brokerage, exchange charge and SEBI fee.
- **Slippage** 0.5 bp per side.

That is about **6.9 bp per round trip**. A stress row doubles the cost.

## Daily return and pass rule

- Daily return per strategy = (sum of that day's net trade returns over the two symbols) / 2. A day without trades
  counts as 0.
- Over 2016–2023, a PASS needs all three:
  - daily mean net > 0
  - **t > 2.5** (many earlier tests failed, so the bar is strict)
  - ≥ 6 of 8 years positive
- A PASS then needs **one** confirm run on 2024–25 (`--mode confirm`). The run refuses unless there is a dev PASS
  with the same config hash.

## Reported, not judged

- cost ×2
- no cost
- a coin-flip side (sha256 of symbol and date)
- gross, cost and net per trade
- per symbol
- long vs short
- the chosen parameters by year

## On a FAIL

There is no retuning on these years. A new idea needs its own pre-registration.
