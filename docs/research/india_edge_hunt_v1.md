# Nifty / Bank Nifty edge hunt v1: everything at once (pre-registration)

**Owner:** Ansh, 21 Dec 2026: "try to find a edge. use everything. all indicators, all algo, all concepts."

**Status:** paper research only. Written and committed **before any real-data run**. Code:
`ml_data/research/india_edge_hunt_v1.py`. Every report prints the config hash.

## Why this needs a different protocol

Testing ~800 rules guarantees "winners" by luck: with N tries the best t-stat of pure noise is about √(2 ln N) ≈ 3.6.
So the pass rule is not "best t > 3". It is: survive a false-discovery-rate correction over **all** rules, then hold
**unchanged** on years the selection never saw.

## Data

- Kite 5-minute NIFTY 50 / NIFTY BANK index bars, 2015–2023 loaded (2015 is warm-up only).
- **Discovery:** 2016–2020. **Validation:** 2021–2023. **Confirm:** 2024–2025, sealed until there are validation
  survivors, then one run. 2026+ is never used.
- Optional: NSE F&O bhavcopy for the gamma regime (GEX v1 method). If it is missing, the gamma filters are skipped.

## Rules tested (every combination)

**27 signals** (an up / down event at a 5-minute bar's close, 09:30–14:30; the gap signal at 09:15):
- RSI(14) 70/30, RSI(2) 95/5, MACD(12,26,9) cross, Bollinger(20,2), z-score(20) ±2, Donchian(20), Keltner(20, 2 ATR),
  Supertrend(10,3), EMA 9/21, EMA 20/50, Stochastic(14,3) 80/20, Williams %R(14), CCI(20) ±100,
  ADX/DMI cross with ADX > 25, Ichimoku tenkan/kijun, Heikin-Ashi flip after 3 bars, 1-hour ROC ≥ 2× usual
- 3 bars in a row, engulfing, inside-bar break
- TWAP cross (no volume in index data, so TWAP stands in for VWAP), previous-day high/low break,
  pivot R1/S1 break, ORB 15 min, ORB 30 min, NR7 day + ORB 30, gap ≥ 1× usual

**× 2 modes:** follow the event, or fade it (fade of a PDH/PDL break = a liquidity sweep).

**× 3 holding times:** 30 min, 1 hour, until 15:20.

**× day filters** (known before the open):
- all days
- with the 50-day trend
- high / low volatility (20-day realised vol vs its 1-year median)
- expiry day
- short / long gamma (if the bhavcopy is present)

**Trade mechanics:**
- One trade per symbol per rule per day: the first allowed event.
- Entry at the next bar's open. No stops.
- Daily return = (sum over the two symbols) / 2, after today's NSE futures round trip (~6.9 bp).

**ML, two models:**
- Gradient boosting on 28 features: all the indicators above as values, distances to PDH/PDL/pivots/TWAP in ATR,
  ORB position, gap, volatility regime, trend, expiry, weekday, time of day, gamma regime.
- Decisions every 30 min, 09:30–13:45. Label: up/down over 1 hour, or until 15:20.
- Walk-forward by year:
  - fit on the years before y−1
  - set the confidence threshold (top 10%) on y−1
  - refit on the years before y
  - trade year y
- First confident decision per symbol per day.

Rules with fewer than 30 discovery trades are reported but not counted.

## Pass rule

1. **Discovery (2016–2020):** one-sided p from the daily net t-stat; Benjamini-Hochberg at FDR 10% over all tested
   rules + ML models.
2. **Validation (2021–2023), same rule, no changes:** mean > 0, t > 2.0, ≥ 2 of 3 years positive.
3. **Confirm (2024–2025), survivors only, once:** mean > 0, t > 2.0, both years positive.

**Reported alongside:**
- the expected best-t-by-luck
- how many of the discovery top 50 stay positive in validation (about 25 = luck)
- gross (no-cost) FDR survivors, to tell "no signal" apart from "signal eaten by costs"
- the best rule per signal family

## Known limits

- The rules overlap heavily, so BH-FDR is approximate. The untouched validation years are the real check.
- Index spot stands in for futures. No stops. No volume indicators (Kite index bars have no volume).
- The order-book heatmap and tick data (since 20 Dec 2026) are too short to test here; they need months.
