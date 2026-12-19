# Nifty / Bank Nifty price-action v1: order-block retest and S/R flip (pre-registration)

**Owner:** Ansh, 19 Dec 2026.

> "CHoCH → BOS → liquidity → price returns to the order block → entry; stop below the OB; target at the liquidity
> above" (his own marked chart).
>
> "A broken resistance becomes support; when it doesn't, look at indicators."

**Status:**
- Paper research only.
- Written and committed **before any of these rules was run on the data**.
- Code: `ml_data/research/india_smc_ob_v1.py`. Every report prints the config hash.

**What is new here.** Earlier SMC work (Nov 2026 close-sweep, Candidate 1 continuation, Dec 2026 SMC score A)
failed. This exact entry was never tested:
- The Nov 2026 CHoCH study listed it as "Model 3: OB in the new leg".
- That study only counted the structure: after a CHoCH, the leg's OB is revisited in 32–43% of cases.
- It marked performance as NOT TESTABLE.

The S/R-flip retest was also never tested (it was listed as "Candidate 2").

## Data

- **Bars:** Kite NIFTY 50 / NIFTY BANK index spot 5-minute bars, 2015-01-09 to 2025-12-31.
  - Futures are proxied by spot.
  - 15-minute bars are built from three 5-minute bars: 09:15, 09:30, … 15:15.
- **Sessions:** a session needs ≥ 70 of its 75 five-minute slots.
- **Structure runs continuously across days,** as on a chart.
- **Dev test years:** 2016–2023. 2015 is warm-up only.
- **2024–2025 are sealed** until a dev PASS. **2026+ is never used.**
- **No parameter is chosen on data:** every number below is fixed here.

## Structure (both timeframes, mirrored for shorts)

### Swings

- A bar is a swing high if:
  - its high is above the highs of the 2 bars before it, and
  - it is ≥ the highs of the 2 bars after it.
- It becomes known 2 bars later (no look-ahead).
- Swing lows are the mirror image.

### Breaks

- A close above the last confirmed swing high that is not yet broken is an up-break.
  - If the trend was down, the break is a **CHoCH**.
  - Otherwise it is a **BOS**.
- The trend then becomes up.
- Down-breaks are the mirror image.

### ATR

- ATR(14) is computed on the timeframe's own bars.

## The three setups

| # | Setup | Armed when | Entry | Stop | Target |
|---|---|---|---|---|---|
| 1 | `ob` | A **CHoCH up**, then a **BOS up**. The setup is armed at that BOS. **Origin** = the lowest low between the broken swing high and the CHoCH bar. **OB** = the last bearish candle (close < open) at or before the origin, back to the broken swing high. Zone = its high … low. | The first later bar whose low ≤ OB high. Fill = min(open, OB high). | OB low − 0.1 × ATR | The highest high from the origin up to the bar before entry |
| 2 | `ob_ema` | As `ob` | As `ob`, and only if EMA(50) of closes is rising (EMA50[t−1] > EMA50[t−11]) | as `ob` | as `ob` |
| 3 | `flip` | Any **up-break** (BOS or CHoCH) of level P | The first later bar whose low ≤ P. Fill = min(open, P). | P − 1.0 × ATR (ATR at the break) | The highest high from the break bar up to the bar before entry |

### Common rules

- **Cancel the setup** if either of these happens before entry:
  - a close below the stop level
  - 60 bars pass (`ob`) or 30 bars pass (`flip`)
- An opposite-direction CHoCH does **not** cancel an armed setup. With 2-bar fractal swings, the pullback into the
  OB usually breaks a minor swing low (the "liquidity" taken in the owner's chart). Only the OB itself (the stop)
  invalidates the idea.
- An opposite CHoCH **does** cancel an `ob` setup that is still waiting for its BOS.
- This was settled on a hand-built example before any real data was run.
- **Skip the trade** if:
  - reward / risk < 1.0, or
  - the fill is at or below the stop.
- **Entry times:** the entry bar must start between 09:30 and 14:30 IST. Earlier or later bars do not fill the
  setup; it stays armed.
- **Same-bar exit rule:** a bar that touches both stop and target counts as a stop. This includes the entry bar.
- **Time exit:** if neither stop nor target is hit, exit at the open of the 15:20 bar (5m) or the 15:15 bar (15m).
  Positions are never held overnight.
- **One position** per symbol, setup and timeframe at a time.

## Measurement

- Every trade is measured in **R** (risk = entry − stop).
- **Cost:** v1's current NSE index-futures round trip (about 6.9 bp of notional), converted to R:
  cost / (risk / entry).
- **Daily return:** (sum of that day's net R over the two symbols) / 2.
- **Pass rule.** There are six tests (3 setups × 2 timeframes), so the bar is strict. Over 2016–2023, a test
  passes only if all of these hold:
  - mean net R per trade > 0
  - daily **t > 3.0**
  - ≥ 6 of 8 years positive
  - ≥ 100 trades
- **After a PASS:** run **one** confirm on 2024–25 (`--mode confirm`). It refuses to run without a dev PASS of the
  same config hash.

## Reported, not judged

- No cost.
- Cost ×2.
- **Mirror baseline:**
  - Opposite side, same entry bar, same stop and target distances.
  - A coin-flip side is picked between the setup trade and its mirror.
- **Per trade:**
  - win rate, and how often the target was hit, the stop was hit, or the trade exited on time
  - average win / loss in R, and profit factor
- **Breakdowns:** per symbol, long vs short, by year.

## On a FAIL

There is no retuning of these rules on these years. A new pre-registration is needed for anything else.
