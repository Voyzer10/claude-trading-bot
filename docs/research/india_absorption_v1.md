# Nifty / Bank Nifty futures absorption v1 (pre-registration)

**Owner:** Ansh, 21 Dec 2026, after an order-flow video: a level where resting limit orders and a resistance zone
overlap, aggressive buyers print heavy volume into it, price does not get through, the asks stay, and the
trader shorts.

**Status:** data collection only. The detector and this test are frozen **before any event was looked at**.
- **Detector:** `ml_shadow/india_absorption.py` (VERSION `india-absorption-v1-1.0.0`).
- **Data:** `trader-india-ticks` → `heat.json` → `absorption.json`, daily, for the current and next NIFTY and
  BANKNIFTY futures.

## Detector (per contract and IST minute, 09:16–15:20)

- **Baseline:** the median traded volume per minute over the previous 30 minutes. At least 10 such minutes are
  needed.
- **Aggression:** the minute's volume is ≥ 2× the baseline, and ≥ 60% of it is on one side (tick rule).
- **Level:**
  - buy aggression → the highest traded bin of the minute
  - sell aggression → the lowest traded bin of the minute
  - bins are 0.5 pt (NIFTY) and 1 pt (BANKNIFTY)
- **Absorption, confirmed 3 minutes later.** Both of these must hold:
  - **Price held:** none of the next 3 minutes trades more than 1 bin beyond the level.
  - **Wall stayed:** the opposite resting depth from the level to 2 bins beyond it still averages ≥ 70% of what
    it was in the aggression minute.
- **Event types:**
  - buyers absorbed at a high → `sell_absorption` (bearish read)
  - sellers absorbed at a low → `buy_absorption` (bullish read)
- **Duplicates:** a same-type event within 10 minutes and 2 bins of an earlier one is dropped.

## Test (run once, when ≥ 40 recorded sessions exist; not before)

- **Trade:** at the confirmation minute's last price, fade the aggression:
  - `sell_absorption` → short
  - `buy_absorption` → long
- **Exits:**
  - main test: 15 minutes later
  - also reported: 5 and 30 minutes, and until 15:20
- **Prices:** the heatmap's per-minute last price, which is close to the futures LTP.
- **Costs:** today's NSE futures round trip, about 6.9 bp, plus 1 tick of extra slippage per side.
- **Statistics:** events are clustered by day, so the t-stat uses daily sums.
- **Pass (main test):** net mean > 0, t > 2.5, and the profit factor is > 1 in both halves of the sample.
- **Reported alongside:**
  - the no-cost result
  - the result of following the aggression instead of fading it
  - a time-matched random-direction baseline
  - each contract and each event type on its own

## Added 21 Dec 2026, also before any event was looked at: HVN confluence and a paper trade per event

The trigger was a second video: an HVN (volume-profile) resistance level, heavy absorption at it, and a target at the
resting liquidity below.

**HVN (high-volume node):**
- Built from the previous recorded session's traded-volume profile of the same contract.
- A node is a bin whose volume is ≥ the 80th percentile of that profile.
- An event is "at HVN" if its level is within 2 bins of a node.
- On the first recorded day, and on a contract's first day after the roll, there is no HVN, so this flag stays empty.

**Paper trade per event** (shown on the dashboard, simulated only):
- Entry: fade the aggression at the confirmation minute's last price.
- Stop: 3 bins beyond the absorption level.
- Target: 2 × the risk taken.
- Time exit: after 30 minutes, or at 15:20 at the latest.
- If a single minute's range reaches both the stop and the target, the stop is assumed hit first.
- Costs: the same NSE futures round trip.

**Secondary tests, reported with the main test and not able to rescue it:**
- (a) the main 15-minute fade restricted to "at HVN" events
- (b) the stop/target paper trade, on all events and on "at HVN" only

**Pass rule** for each: net mean > 0, t > 2.5 on daily sums, and profit factor > 1 in both halves of the sample.

**Not modelled:** the video's "target liquidity" (large resting orders further away). Kite's 5 levels cannot see
it, so the fixed 2R target stands in for it.

## Known limits

- Kite shows only 5 levels a side, so walls further from the price are invisible.
- The tick rule only approximates aggressor side; it is not exchange-tagged.
- Spoofed orders can look like walls.
- Only days with a Zerodha login are recorded.
