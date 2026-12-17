# US futures v2 (real CME 1-minute data): pre-registration

Owner: Ansh, 17 Dec 2026 ("most important thing is to find an edge"). This is paper research only: an Indian resident
may not trade foreign futures under LRS. This document was written and committed **before any result on the
downloaded futures data was seen**. Code: `ml_data/research/futures_v2.py`; every report prints the config hash.

## Data

- **Source:** Databento `GLBX.MDP3` `ohlcv-1m`, downloaded 17 Dec 2026 (79 files, verified).
- **Contracts:** the volume-ranked front contract (`ROOT.v.0`) of ES, NQ, RTY, YM, ZN, CL, GC and 6E, 2016–2025.
- **Prices:** raw. **A return that would cross a contract roll is dropped.**
- **RTY** has no 2016 data (it moved to CME in 2017).
- **Dev test years:** 2018–2023. 2016–2017 are used only for training and for the first thresholds.
- **2024–2025 are sealed** until a dev PASS. Databento flags three degraded days in 2025.
- **2026+ was never downloaded.**

## Why these three ideas

Every earlier test used stock or ETF regular-hours data: intraday ML, event days, SMC, ETF timing, ORB, gap fade
and daily anomalies. All failed, mostly because their gross edge was smaller than their cost. These three ideas
use information that only futures have: trading before the US open, and other asset classes.

| Strategy | Rule | Chosen on the prior year |
|---|---|---|
| `macro_830` | ES, NQ and ZN. Measure the 08:30→08:35 ET move (the US data-release minute) and divide it by its own median size over the previous 60 sessions to get z. If \|z\| ≥ k, follow the move at 08:35 (next 1-minute open) and exit at 09:30. | k ∈ {3, 5, 8} |
| `europe_open` | ES, NQ, 6E and GC. Measure the 03:00→03:30 ET move (London open), scaled the same way. If \|z\| ≥ k, follow it at 03:30 and exit at 09:30. | k ∈ {2, 3, 4} |
| `cross_asset` | A gradient-boosting regressor predicts ES and NQ over the next 30 minutes, at 10:00, 10:30, …, 15:30 ET. Features: tod, target, and for each of the 8 futures the 5/15/30/60-minute returns, the return since 09:30 and the overnight return (16:00 → 09:30). It is trained on all earlier years. It trades when \|pred\| ≥ margin × round-trip cost. | margin ∈ {0, 0.5, …, 6}, needs ≥ 0.2 trades/day |

## Common rules

- Entry is at the next 1-minute bar's open.
- **At most 3 trades a day per strategy**: the earliest first, ties broken by \|z\| or \|pred\|. One open trade per
  contract at a time.
- Daily return = sum of that day's net trade returns / 3.

## Costs

Cost per side = (slippage + commission) / notional of one micro contract (MES, MNQ, M2K, MYM, MCL, MGC, M6E; ZN is
the full contract):

- Slippage is ½ tick normally and **1 tick at 08:35**.
- Commission is $0.85 per side, or $2.50 for ZN.
- A stress row doubles the cost.

## Pass rule (per strategy)

Three strategies are tested on top of many earlier tests, so the bar is strict. Over 2018–2023:

- daily mean net > 0
- **t > 2.5**
- ≥ 4 of 6 years positive

A PASS then needs **one** confirm run on 2024–25 before anything else, such as a paper bot.

## Reported, not judged

- cost ×2
- no cost
- a coin-flip side
- gross, cost and net per trade
- per contract
- long vs short
- the chosen thresholds by year

## On a FAIL

There is no retuning on these years. A new idea needs its own pre-registration, and it is counted in the research log.
