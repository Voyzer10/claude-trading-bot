# US index futures (ETF proxy), v1: pre-registration

**Owner:** Ansh, 17 Dec 2026. The request: "US futures, max 3 trades a day, fewer trades = lower fees".

**Status:** paper research only.
- Under LRS, an Indian resident may not trade foreign futures or send them margin.
- Nothing here places an order.

This document was written and committed **before any result on real data was seen**.
- Code: `ml_data/research/futures_proxy_v1.py`.
- Every report prints the config hash.

## Question

The question is whether any of three intraday rules makes money after micro-futures costs, under a hard limit of
3 trades a day, on the US index futures (ES, NQ, RTY, YM). The three rules are a fixed opening-range breakout, a gap
fade, and the ETF-timing model.

## Data

**No futures data yet.** SPY, QQQ, IWM and DIA 5m bars (already in `<root>/etf`) stand in for ES, NQ, RTY and YM.
- In regular hours an index ETF and its future move together. The basis drifts by a fraction of a basis point a day.
- Only the regular session is tested.

Market breadth for the model comes from the stock samples, as in `etf_intraday_v1`.

**Years:**
- Dev years are 2019–2023. 2018 is used only to choose the 2019 parameters.
- **2024–2025 stay sealed** until a dev PASS. Then there is one confirm run, logged with the config hash.
- **2026+ is never read.**

## Costs

- **Base:** 0.75 bp per side (1.5 bp round trip). This is about one tick plus commission on the micro contracts.
- **Stress:** 1.5 bp per side.
- For comparison, the ETF test cost ~2–3 bp and stocks cost ~6–7 bp.

## Shared rules

- Signals use closed 5m bars. Entry is at the next bar's open. Nothing is held overnight.
- **At most 3 trades a day** across the four instruments. The first three in time are taken; ties go by signal
  strength.
- One open trade per instrument at a time.
- Daily return = sum of the day's net trade returns / 3. Each trade is 1/3 of capital at 1x notional.

## Strategies

| Strategy | Rule | Chosen on the prior year |
|---|---|---|
| `orb` | First 5m close after 10:00 ET above the 09:30–10:00 high → long; below the low → short. Stop: a close back through the far side, exit at the next bar's open. Otherwise exit at the session's last bar. Last signal is on the bar closing at 15:00. | nothing |
| `gap_fade` | Open vs previous regular close ≥ g → fade at 09:35. Exit at the close of the first bar that trades back to the previous close, otherwise at the 11:30 bar close. | g ∈ {0.25, 0.5, 0.75, 1.0}%: the best positive mean daily net. If none is positive, no trades. |
| `model` | `etf_intraday_v1` gradient boosting (ETF features + breadth, 60-minute label). Decisions hourly 10:00–15:00, trained on all 25 ETFs, traded only on the four index ETFs, when \|pred\| ≥ margin × round-trip cost. | margin ∈ {0, 0.5, …, 6}: the best positive mean daily net with ≥ 0.2 trades/day |

## Pass rule (per strategy)

Three strategies are tested, and `etf_intraday_v1` already used these dev years, so the bar is stricter:

- daily mean net > 0
- **t > 2.5**
- ≥ 4 of 5 dev years positive

Reported but not judged:
- cost ×2 and no cost
- a coin-flip side on the same trades
- gross and net per trade
- results per instrument and long vs short

## Prior evidence

`etf_intraday_v1` (the same model at ETF costs) failed: last30 t −0.07, h60 t 0.10. The futures cost is 1–2 bp
lower, so the model can only pass if its gross edge sits in that gap. Index futures are among the most efficient
markets.

## After the result

**On a dev PASS:**
1. One confirm run on 2024–25.
2. If it holds, a paper bot ("US Futures (paper)", ETF prices with futures costs, max 3 trades/day) by PR.
3. Real futures data (for example Databento) only after that.

**On a FAIL:** stop. No retuning on these years.
