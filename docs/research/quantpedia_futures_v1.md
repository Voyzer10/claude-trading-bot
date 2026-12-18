# Quantpedia futures strategies, v1: pre-registration

- **Owner:** Ansh, 18 Dec 2026 ("find an F&O strategy on Quantpedia").
- **Scope:** paper research only. Under LRS, an Indian resident may not trade foreign futures.
- **Written:** this file was committed **before any result was seen**.
- **Code:** `ml_data/research/quantpedia_futures_v1.py`. Every report prints the config hash.

## Strategies (from Quantpedia's free list; textbook rules, nothing fitted)

| Strategy | Quantpedia | Rule | Data |
|---|---|---|---|
| `tom` | #0041 Turn of the Month in Equity Indexes (7.2% / 6.9% vol) | Long ES, NQ, RTY and YM from the 16:00 ET close of the session before the month's last session to the 16:00 ET close of the third session of the next month (4 sessions). Equal weight, 1x notional. | 1-minute CME bars already downloaded |
| `tsmom` | #0118 Time Series Momentum (20.7% / 15.7% vol) | At each month end, for each of 28 futures: the sign of the last 252 sessions' return. Position = sign × 10% / 60-session annualised vol, capped at 5x. Portfolio = mean over instruments. Monthly. | daily CME bars (`--tf 1d`) |
| `st_reversal` | #0071 Short Term Reversal with Futures (29.6% / 31.4% vol), simplified | Each Friday: long the quarter of instruments with the lowest 5-session return, short the quarter with the highest. Same risk weights. Held one week. | daily CME bars |

The daily universe is 28 contracts:
- **Index:** ES, NQ, RTY, YM
- **Rates:** ZT, ZF, ZN, ZB
- **FX:** 6E, 6J, 6B, 6A, 6C, 6S
- **Energy:** CL, NG, RB, HO
- **Metals:** GC, SI, HG
- **Grains:** ZC, ZS, ZW, ZL, ZM
- **Livestock:** LE, HE

Prices come from the volume-ranked front contract (`ROOT.v.0`). **A return that would cross a contract roll is dropped.**

## Costs

- **`tom`:** micro-contract half tick plus commission per side, as in futures v2.
- **Daily strategies:** 1 bp per side of the traded notional.
- **Stress:** both are also run at 2× cost.

## Pass rule (per strategy)

Dev test years are 2018–2023; 2016–2017 are lookback only. A strategy passes if all three hold:

- mean > 0
- **t > 2.5**
- ≥ 4 of 6 years positive

`tom` is judged on its monthly series; the daily strategies on their daily series.

**Reported but not judged:**
- gross and cost ×2 results
- for `tom`: per-trade gross, cost and net; results per contract; the average return of **any** 4-session long window, to show whether turn of the month beats simply being long

**Data seal:** 2024–2025 stay sealed until a dev PASS. After that, one confirm run is logged with the config hash. 2026+ is never read.

## Prior expectations

- **`tom`** is one of the best-documented calendar effects. Its edge per trade is small, a few tens of bps, and it trades once a month.
- **`tsmom`'s** published record relies on decades and 50+ markets. With 28 markets and 6 test years the test has little power.
- **None of these claims anything like 10% per trade.** Any such number would come from leverage, not from the edge.

## On a FAIL

There is no retuning on these years.
