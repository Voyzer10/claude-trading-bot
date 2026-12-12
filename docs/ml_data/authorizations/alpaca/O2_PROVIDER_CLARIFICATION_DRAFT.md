# O-2 Alpaca Provider Clarification Request Draft (FOR OWNER REVIEW — NOT SENT)

**Status:** `PROPOSED DRAFT FOR OWNER REVIEW ONLY — NO EMAIL, TICKET, OR CONTACT SENT`  
**Intended Recipient Channel (when Owner chooses to submit):** Alpaca Market Data / Brokerage Support (`marketdata@alpaca.markets` / support portal; **do not include API keys, secrets, or account passwords**)  
**Trigger:** `Basic Market Data Product T&Cs` & `Brokerage Customer Agreement` market-data retention clauses are absent from the local repository (`OD-AGREEMENT` / `R3-01`).

---

## Draft Inquiry Text (Ready for Owner Review & Manual Submission)

> **Subject:** Clarification on Governing Terms and Historical Market Data Storage/Retention for Alpaca Basic Plan (Paper / Internal Research Only)
>
> Hello Alpaca Market Data / Support Team,
>
> I maintain an Alpaca account on the **Basic** market-data plan and am completing an internal compliance review before running a small, bounded historical research pilot (`4` US equity symbols, `5-minute` raw OHLCV bars over two short windows in `2016` and `2017`, `<= 150` total HTTP requests). Before persisting any downloaded bars locally, I want to confirm the exact contractual terms governing my account:
>
> **Intended Usage Profile:**
> - **Account context:** Paper trading environment only — **no live brokerage execution** or real-money orders.
> - **Scope:** Internal personal quantitative research and machine-learning model development (bounded historical pilot only).
> - **Redistribution:** **None** — no sharing, republishing, external API/UI exposure, or commercial redistribution of raw or derived data.
> - **Rate Discipline:** Strict client-side rate limit capped conservatively at `<= 100` requests per minute across all processes.
>
> **Please confirm in writing (and provide links/copies of the applicable documents where available):**
> 1. **Governing Agreement & Product Terms (`MSA §2(b)`):** Does my Basic market-data access (used with paper-trading credentials) fall under the *Alpaca Brokerage Customer Agreement* / *Alpaca Terms and Conditions*, or the *Master Market Data Services User Agreement (`Oct 19, 2026`)*? Could you share or point me to the current **Basic Market Data Product T&Cs**?
> 2. **Active-Subscription Local Storage:** Under those governing terms and Basic Product T&Cs, may historical SIP `5-minute` OHLCV bars retrieved via `GET /v2/stocks/bars` be stored locally on my machine (e.g. Parquet / SQLite) during an active Basic account/subscription for private research?
> 3. **Internal ML Research, Backtesting & Non-Display Use (`MSA §9(c)` & `§9(i)`):** Under the Basic plan terms governing my account, are local automated backtesting, feature computation, and internal ML model training/evaluation permitted without an additional Order Form or Non-Display amendment, or is written permission / a paid plan required?
> 4. **Post-Termination Deletion (`MSA §20(d)`):** If I later close my account or terminate the Basic market-data plan, must all stored raw historical bars and any reconstructible derived features (from which underlying bar prices could be recalculated) be deleted within **5 business days** (and certified on request)?
> 5. **Retention of Non-Reconstructible Model Outputs:** After any termination and deletion of stored Market Data, may trained model weights, aggregate performance statistics, or signals that cannot identify, recalculate, or substitute for Market Data (`Customer Output`) be retained?
> 6. **Separate Written Permission:** Is any additional written permission, Order Form, or third-party SIP/exchange notice required for the small bounded pilot described above?
>
> Thank you for clarifying the exact document versions and rules applicable to my Basic account.

---

## Pre-Submission Owner Checklist
- [ ] Verify exact account email / login association privately before sending from Owner's registered email.
- [ ] Confirm zero `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, or internal file paths appear in any outbound message.
- [ ] Archive Alpaca's written reply + attached/linked `Basic Product T&Cs` / `Customer Agreement` cleanly under `local_market_data/authorizations/alpaca/` (with SHA-256) so `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.*` can reference real evidence rather than assumptions.
