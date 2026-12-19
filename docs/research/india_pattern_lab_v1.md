# Nifty / Bank Nifty pattern lab v1: price-action concepts, pattern catalogue, model and confidence table (pre-registration)

**Owner:** Ansh, 19 Dec 2026. His plan, in short:

1. Teach the model the concepts one by one: support / resistance, candlesticks (doji and its types, and the
   others), smart money concepts (CHoCH, BOS, liquidity sweep, FVG, OB).
2. Let it find patterns in the historical data.
3. Do not backtest yet. First understand how many patterns it found, whether a profitable strategy can come out of
   them, and at what confidence a trade should be taken.

**Status.**
- Research only. **No strategy and no trade come out of this run.**
- Written and committed **before any real-data run**.
- Code: `ml_data/research/india_pattern_lab_v1.py`. Every report prints the config hash.

**How the model "learns" a concept.** A gradient-boosting model cannot read explanations. Each concept is therefore
written down as an exact numeric definition, computed on every bar and given to the model as a feature. The
definitions below are the teaching. Each one is code that can be read and checked.

## Data and timeframe

- **Bars:** Kite NIFTY 50 / NIFTY BANK index spot, 2015–2023.
  - 15-minute bars (09:15 … 15:15), built from the 5-minute files.
  - Sessions with ≥ 70 of 75 five-minute slots.
- **2024–2025 stay sealed.** 2026+ is never used.
- **Notation, per bar:**
  - range r = H − L
  - body b = |C − O|
  - upper wick u = H − max(O, C)
  - lower wick w = min(O, C) − L
- **Context:**
  - Up-context when C[t−1] > EMA20[t−1], otherwise down-context.
  - ATR = ATR(14) of 15-minute bars.

## The concepts (features at a bar's close: nothing from later bars)

### Candlesticks (1 = present)

**Doji (body ≤ 0.1 r):**
- `doji`: every doji.
- `doji_long_legged`: u ≥ 0.3 r and w ≥ 0.3 r.
- `doji_dragonfly`: u ≤ 0.1 r and w ≥ 0.6 r.
- `doji_gravestone`: w ≤ 0.1 r and u ≥ 0.6 r.

**Long lower wick** (b > 0.1 r, w ≥ 2b, u ≤ 0.25 r):
- `hammer` in down-context.
- `hanging_man` in up-context.

**Long upper wick** (b > 0.1 r, u ≥ 2b, w ≤ 0.25 r):
- `inv_hammer` in down-context.
- `shooting_star` in up-context.

**One-bar body shapes:**
- `marubozu_bull` / `marubozu_bear`: b ≥ 0.9 r.
- `spinning_top`: 0.1 r < b ≤ 0.3 r, u ≥ 0.25 r and w ≥ 0.25 r.

**Two-bar patterns:**
- `engulf_bull`: the previous bar is bearish; this bar is bullish, opens ≤ the previous close, closes ≥ the previous
  open, and has the bigger body. `engulf_bear` is the mirror.
- `harami_bull`: the previous bar is bearish with body ≥ 0.5 of its range; this bar is bullish with its body inside
  the previous body. `harami_bear` is the mirror.
- `piercing`: the previous bar is bearish with body ≥ 0.5 of its range; this bar opens ≤ the previous close and
  closes above the previous body's midpoint but below its open. `dark_cloud` is the mirror.

**Three-bar patterns:**
- `morning_star`: bar t−2 is bearish with body ≥ 0.5 r; bar t−1 has body ≤ 0.3 r; bar t is bullish and closes
  above bar t−2's body midpoint. `evening_star` is the mirror.
- `three_soldiers`: three bullish bars in a row, each closing higher, each with body ≥ 0.5 r. `three_crows` is the
  mirror.

**Range patterns:**
- `inside_bar`: H < H[t−1] and L > L[t−1].
- `outside_bar`: H > H[t−1] and L < L[t−1].

### Support / resistance (in ATR)

- **Swing levels:**
  - Distance to the last confirmed swing high and swing low. Swings are 2-bar fractals, as in `india_smc_ob_v1`.
  - How many of the last 100 bars came within 0.25 ATR of each level ("touches").
- **Previous day:** distance to the previous day's high, low and close.
- **Round numbers:** distance to the nearest round number (NIFTY: 100s, BANKNIFTY: 500s).
- **`flip_retest` (broken resistance becomes support):**
  - **+1** within 30 bars after an up-break of level P, when L ≤ P + 0.25 ATR and C ≥ P.
  - **−1** for the mirror after a down-break.

### Smart money concepts

- **Trend and breaks:**
  - The trend (+1 / −1).
  - Direction of the last CHoCH, and bars since it.
  - Direction of the last BOS, and bars since it.
  - Number of BOS since the last CHoCH.
  - A break on this bar: +2 = CHoCH up, +1 = BOS up, −1 = BOS down, −2 = CHoCH down.
- **Liquidity sweep:**
  - `sweep_bull`: the low trades below the last swing low and the bar closes back above it.
  - `sweep_bear`: the mirror.
- **FVG:**
  - **New gap:**
    - `fvg_bull_new` when L[t] > H[t−2].
    - `fvg_bear_new` when H[t] < L[t−2].
  - **Which gaps count:** a gap counts only when its size is ≥ 0.1 ATR and it is ≤ 24 bars old.
  - **Filled:** a bull gap is filled by a close below its bottom; a bear gap by a close above its top.
  - **Price inside a gap:** `in_bull_fvg` / `in_bear_fvg` when the bar trades into an unfilled gap.
- **Order block:**
  - `in_bull_ob` = the bar trades into the armed bull OB zone and closes inside or above it. The zone and its arming
    are exactly as in `india_smc_ob_v1` (CHoCH, BOS, origin OB).
  - `in_bear_ob` is the mirror.

### Indicators and context

- RSI(14).
- EMA20 slope over 5 bars, in ATR.
- Distance of the close from EMA50, in ATR.
- ATR in bp of price.
- ATR rank within the last 250 bars.
- Bar of the day (0–24) and day of the week.
- Expiry day (v1 calendar).
- The day's gap and the day's move so far, in ATR.

## What happens next after each bar (the label)

- **Entry:** at the next bar's open. Only bars whose entry starts between 09:30 and 14:30 IST.
- **Barriers:** +1 ATR and −1 ATR around the entry.
- **Label:** whichever barrier is touched first.
  - A bar touching both counts as "both" (unresolved).
  - If neither is touched by the 15:15 bar, the trade exits at that bar's open ("time").
- **R for a long:** +1, −1, or the time exit in ATR. For a short, the mirror. "Both" counts as −1 for either side.
- **Cost in R:** v1's current NSE index-futures round trip (about 6.9 bp) × price / ATR.

## Part 1: pattern catalogue (no model)

- **What is measured:**
  - Each directional pattern (bullish +1, bearish −1) is traded in its own direction.
  - Neutral patterns (dojis, spinning top, inside/outside bar) are reported with both sides.
- **Two eras:** 2016–2019 and 2020–2023. Per era:
  - n
  - P(up first)
  - the base rate
  - mean gross R in the pattern's direction
  - mean net R
  - t
- **Same-bar pairs:** every same-direction pair of directional flags is reported the same way (e.g. `sweep_bull` +
  `engulf_bull`, `in_bull_ob` + `hammer`).
- **Counts as "found"** when, in **both** eras:
  - n ≥ 200
  - net R > 0
  - t of the per-bar net R > 2.0 (pairs: > 3.0)

  The report states how many single patterns and pairs were found.

## Part 2: model

- **Model:** HistGradientBoostingClassifier, fixed settings:
  - 300 iterations, learning rate 0.05, 31 leaves
  - min 200 samples per leaf, L2 1.0, seed 0
- **Training:** on all features; label = up first (resolved bars only).
- **Walk-forward:** for each test year 2018–2023, train on all earlier years from 2015 on.
- **Reported:**
  - AUC per year.
  - Permutation importance on the pooled out-of-sample bars (AUC, 3 repeats): which concepts the model actually used.

## Part 3: confidence table (the "at what % to trade" question)

- **Confidence** = max(p, 1 − p). Side = up if p ≥ 0.5.
- **Two tables, out of sample 2018–2023:**
  - by buckets 50–55, 55–60, 60–65, 65–70 and 70%+
  - for "confidence ≥ θ" with θ ∈ {55, 60, 65, 70}%
- **Each row reports:**
  - trades per day
  - the actual hit rate (the calibration check)
  - mean gross, cost and net R
  - net R per year
  - daily t (the day's net R averaged over its trades, the two symbols averaged)

## Part 4: discovery: patterns nobody named (owner, 19 Dec 2026)

The model should also report patterns outside the list above, so that they can be backtested later. Both methods
learn on **2016–2019 only** and are judged on **2020–2023**, which they never saw.

### Rule mining

- A DecisionTreeClassifier (depth 3, min 1,000 samples per leaf, seed 0) is fitted on every feature, with label =
  up first, on 2016–2019.
- Each leaf is one readable rule (e.g. "bar_of_day ≤ 3.5 and day_gap > 1.2 and rsi14 > 70").
- Its side is up if the leaf's 2016–19 P(up) ≥ 0.5, otherwise down.

### Shape clusters

- Each bar is described by the last 6 bars' body (C − O), range (H − L) and close-to-close move, all in ATR:
  18 numbers.
- KMeans (k = 30, seed 0, on standardised values) is fitted on 2016–2019.
- Each cluster is a chart shape. Its side comes from the 2016–19 P(up) of its bars.
- 2020–23 bars are assigned to the nearest cluster.

### When a discovery counts as found

A rule or cluster is **found** when, in 2020–2023:
- n ≥ 200
- net R > 0 on its side
- t > 3.0
- its gross R beats the gross R of **all** 2020–23 bars on the same side, with t > 3.0 on the difference. Without
  this check, a market that simply drifted one way would make every group look "found".

The report lists, for every rule and cluster:
- the rule text, or the cluster's average shape
- the 2016–19 and 2020–23 statistics

Anything found is only a candidate. It needs its own pre-registered trading study and the 2024–25 confirm.

## Decision rule

A level θ is **worth taking forward** only if the "≥ θ" row has all of these:
- ≥ 100 trades
- net R > 0
- daily t > 3.0
- ≥ 5 of 6 out-of-sample years positive

Taking it forward means a separate, pre-registered trading study with non-overlapping trades, then **one** confirm
on 2024–2025.

If no level qualifies, the answer is: the model, with these concepts, has no confidence level worth trading.
