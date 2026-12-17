# Quantpedia daily anomalies, v1: pre-registration

Owner: Ansh, 17 Dec 2026. The three strategies come from Quantpedia's free list and are run on our daily US panel
(paper research). This document was written and committed **before any result on real data was seen**. Code:
`ml_data/research/quantpedia_daily_v1.py`; every report prints the config hash.

## Question

Do three textbook low-frequency stock anomalies still beat a plain equal-weight basket of liquid US stocks after
costs in 2019–2023? Turnover is low, so costs matter far less than in our intraday tests.

## Strategies (nothing fitted; textbook parameters)

| Strategy (Quantpedia #) | Rebalance | Signal at the close of the signal day | Long book |
|---|---|---|---|
| `momentum_12_1` (#14) | monthly (last session of the month) | return from t−252 to t−21 sessions | top decile |
| `st_reversal` (#13) | weekly (last session of the ISO week) | last 5 sessions' return | bottom decile (last week's losers) |
| `low_vol` (#7) | monthly | 252-session volatility of daily returns | lowest-volatility decile |

- **Universe at each signal date.** Start from `tradable_v1`: price ≥ $5, ≥ $1M median dollar volume, ≥ 1 year of
  history, common stock, all known the day before. Keep the 1,000 largest by 20-day median dollar volume.
- **Trading.** Trades happen at the next session's open. Each book is equal weight and held buy-and-hold until the
  next rebalance.
- **Returns.** Close-to-close total returns from the panel, so dividends and splits are included. On a rebalance
  day the old book earns the overnight move and the new book earns open → close.
- **Costs.** 5 bp per side on the traded weight; the stress row uses 10 bp.

## Judged, per strategy

The judged series is the long book's daily return minus the equal-weight top-1000 benchmark, net of the long book's
costs. This is what the owner could actually hold, with no shorting. Over 2019–2023 a strategy passes if:

- the mean is > 0,
- **t > 2.3** (three strategies are tested), and
- at least 4 of 5 years are positive.

## Reported, not judged

- The cost ×2 row.
- Long-short: top minus bottom decile, both legs' costs, no borrow fee.
- The raw long-only return.
- The benchmark itself.
- The long book's beta to the benchmark.

## Data rules

- 2017–2018 are used only for lookbacks.
- **2024–2025 stay sealed** until a dev PASS. After a PASS there is one confirm run, logged with the config hash.
- **2026+ is never read.**

## Known biases (in the report)

- **Survivorship.** Alpaca's inactive list covers only part of the names delisted since 2016. This flatters the
  reversal long leg (losers that later died) most.
- **Missing returns.** A missing return counts as 0, not as the delisting loss.
- **Low-vol and beta.** Low-vol has a beta below 1, so in a strong bull year it lags the benchmark even if it works
  risk-adjusted. The beta is reported, but the rule judges plain excess return.

## After the result

**On a PASS and a confirm**, the next step is a paper "monthly portfolio" bot by PR, with a few trades a month and
near-zero cost drag. **On a FAIL** we stop; there is no retuning on these years.
