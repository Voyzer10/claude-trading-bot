# SMC score model A, v1: pre-registration

Owner: Ansh, 17 Dec 2026 ("80% SMC, 18% indicators, 2% support/resistance; option A, rule-based").
Written and committed **before any result on real data was seen**. Code: `ml_data/research/smc_score_a.py`
(config hash printed in every report). Research only; paper trading only.

## Question

Does a fixed-weight score built mostly from SMC concepts (CHoCH, BOS, liquidity sweep, FVG, order block),
confirmed by indicators and support/resistance, make money after costs on US stocks, 5-minute bars, 60-minute holds?

## Data

- Alpaca SIP 5m bars already in the store (regular session only, raw prices), the prior-year top-500 universe
  (`universe/intraday_top500_v1.membership.json`, the same as intraday v1.2).
- Dev years 2019–2023 (2018 only to choose the 2019 threshold). **2024–2025 sealed** until a dev PASS; then one
  confirm run, logged in `confirm_log.jsonl` with the config hash. **2026+ is never read.**

## Score (every component in [−1, +1], + = bullish; nothing fitted)

| Block | Weight | Components (equal weight inside the block) |
|---|---|---|
| SMC | 80% | trend (direction of the last BOS/CHoCH on 3-bar fractal swings); break (CHoCH in the last 6 bars ±1, BOS ±0.5); liquidity sweep (wick through the last swing low/high that closes back inside, last 6 bars); FVG (price back inside the latest unfilled gap ≥ 0.1 ATR, ≤ 24 bars old); order block (price tapping the last opposite candle before the latest break, ≤ 48 bars old, killed by a close through it) |
| Indicators | 18% | MACD(12,26,9) histogram / 0.1 ATR; (RSI14 − 50)/20; close vs session VWAP; order-flow proxy (EMA3 of body/range × relative volume) |
| S/R | 2% | within 0.3 ATR above the previous day's high/low/close = +1 (support), within 0.3 ATR below = −1 |

`score = 0.80·SMC + 0.18·IND + 0.02·SR`. Structure runs across days inside each quarter's file and starts again at
the next file (about 2 sessions of warm-up, no signals).

## Trades

- Signal on a bar closing 10:00–15:00 ET: long if `score ≥ θ`, short if `score ≤ −θ`.
- Entry at the next bar's open (it must print), exit at the close of the bar ending 60 minutes later, or at the
  session's last bar. One position per symbol at a time. Nothing overnight.
- Cost per side = max(1.5 bp, ½ × Abdi-Ranaldo spread of the previous 5 days + 1 bp), default 3 bp.
- θ ∈ {0.25, 0.35, 0.45, 0.55, 0.65}. θ for year Y is the value with the best **positive** mean daily net on Y−1. If
  none was positive, there are no trades in Y.

## Pass rule (variant A only)

Daily return = mean net return of the trades opened that day (0 on trading days without trades), over 2019–2023:

- mean > 0
- t-stat > 2.0
- at least 4 of 5 years positive

## Reported, not judged

- Cost ×1.5, no cost.
- Coin-flip side on the same trades.
- `smc_only` (1/0/0) and `ind_only` (0/1/0) variants.
- Net per trade and long/short.
- For each SMC component: net with vs without it agreeing with the trade.

## Prior evidence (read before running)

The rule-based BOS / sweep / CHoCH / OB / FVG studies of Nov 2026 lost after costs in every market and timeframe,
with gross ≈ 0R. In the linear ML bot the SMC features got ~1.3% of the weight. A FAIL is the expected outcome; a
PASS would need the confirm run before any forward paper bot.

## After the result

Whatever the dev verdict, the owner asked for a side-by-side forward comparison with the linear bot and Event h60.
That is a separate step (a paper bot + a Compare tab, by PR), and it must not change θ or the weights on forward data.
