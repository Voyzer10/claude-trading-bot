# O-2 Prerequisites Matrix: `R3-01` (Applicable Agreement) & `R3-13` (Subscriber Eligibility)

**Audit Basis:** `01_ALPACA_APPLICABLE_AGREEMENT_AUDIT.md` (`2026-12-10`), `16_UNKNOWN_AND_BLOCKED_ITEMS.md`, `O2_OWNER_APPROVAL_REQUIRED.md`, and archived texts under `local_market_data/phase2_3_independent_review_v1/external_sources_text/`.

---

## 1. `R3-01` / `OD-AGREEMENT` — Applicable Governing Agreement

**Current Status:** **`BLOCKED / OWNER_DECISION_REQUIRED`** *(VERIFIED FACT: unresolved across Phase 2.4, Phase 2.5, and current repository)*

| Dimension | Finding & Status Tag | Exact Supporting Evidence or Gap | Minimum Evidence Required to Close |
|---|---|---|---|
| **Account Type (`Brokerage` vs `Market-Data Only`)** | **`UNKNOWN`** (`BLOCKED`) | **VERIFIED FACT:** Repo uses `PK...` paper-trading API keys (`alpaca_adapter` / `a1_entitlement_probe`), indicating a paper/brokerage-linked login context (`MSA §2(b)`, `Alpaca T&Cs L30–31`), **not** a standalone Market Data Account (`MSA §2(a)`). However, no dashboard screenshot, onboarding receipt, or account-type record is archived. | Owner statement + redacted (secret-free) Alpaca account onboarding/agreement screenshot or confirmation showing account entity (`Alpaca Securities, LLC` vs `AlpacaDB, Inc.`) and plan (`Basic`). |
| **Notice Moving Data Under `MSA`** | **`UNKNOWN`** | **VERIFIED FACT:** `MSA §2(b)` stipulates market data via a Brokerage Account (explicitly including `'Basic'` or `'Pro'`) remains governed by `Alpaca Brokerage Agreements` **unless and until Alpaca notifies the customer** that it is governed by the `MSA`. | Confirmation from Owner (or Alpaca email/portal notice, credential-free) whether Alpaca migrated the account to `MSA (Oct 19, 2026)` or kept it under `Brokerage Agreements`. |
| **`Alpaca Brokerage Customer Agreement`** | **`UNKNOWN` (MISSING FILE)** | **VERIFIED FACT:** Not archived anywhere in repository. | Export/archive the exact credential-free `Alpaca Customer Agreement` PDF/text accepted at onboarding + compute SHA-256. |
| **`Basic Market Data Product T&Cs` / `Order Form`** | **`UNKNOWN` (MISSING FILE)** | **VERIFIED FACT:** `MSA §3(a)/(c)` subordinates general MSA clauses to product-specific `Product T&Cs` or an executed `Order Form`; neither is in repository. | Archived copy of current `Basic` market data terms/FAQ/Product T&Cs or written Alpaca response (`O2_PROVIDER_PERMISSION_REQUIRED.md` / `O2_PROVIDER_CLARIFICATION_DRAFT.md`). |
| **Governing Agreement Rule Applied Today** | **`CONTRACTUAL REQUIREMENT` (Conservative Fail-Closed)** | Per `01_ALPACA_APPLICABLE_AGREEMENT_AUDIT.md §2`: `MSA (Oct 19, 2026)` stays the operative conservative constraint for retention (`§20(d)`) and Non-Display (`§9(c)`) until contradictory `Brokerage` / `Product T&Cs` are archived. | — |

---

## 2. `R3-13` — Subscriber Eligibility & Classification

**Current Status:** **`UNKNOWN / OWNER_INPUT_REQUIRED`** *(VERIFIED FACT: never inferred from being on the free `Basic` plan)*

| Eligibility Dimension | Exact Contractual Rule (`CONTRACTUAL REQUIREMENT`) | Current Evidence Status | Minimum Owner Input / Verification Needed |
|---|---|---|---|
| **Natural Person vs Legal Entity** | `MSA §8(a)`: *"An entity is a Professional unless the applicable Product T&Cs provide otherwise."* | **`UNKNOWN` (`BLOCKED`)** — Repo contains zero KYC/account-holder identity records (rightfully excluded). Cannot infer from `Basic` tier. | Owner attestation confirming account is opened and used solely as a **natural person** (individual) for private personal research. |
| **Non-Professional Definition (`U.S.` & Non-`U.S.` Functional Test)** | `MSA §8(b)`: Natural person receiving data solely for personal, non-business use who is **not** SEC/CFTC/state/exchange/SRO-registered, an Investment Advisers Act `§202(a)(11)` adviser, or performing equivalent exempt bank/financial functions. **Explicit outside-U.S. rule:** *"A natural person who works outside the United States is not a Non-Professional if he or she performs functions that would disqualify a person working in the United States."* Also `NASDAQ GSA §12` & `NYSE Exhibit B §2 / ¶12`. | **`UNKNOWN` (`BLOCKED`)** — No Non-Professional certification or eligibility record is archived in repo. | Owner completes private eligibility review against `MSA §8(b)`, `NASDAQ GSA §12`, and `NYSE Exhibit B ¶12` and records non-secret written attestation (without disclosing unnecessary personal details). |
| **U.S. Resident / Local Jurisdiction Clauses** | `Alpaca T&Cs` (`BT&C` clause noted in `01_ALPACA_APPLICABLE_AGREEMENT_AUDIT.md §3–4`): *"The Content and the Service are intended for United States residents only."* Plus `MSA §5(a)` / `§21`: Local Jurisdiction law compliance & non-sanctioned jurisdiction representation. | **`UNKNOWN` (`BLOCKED`)** — Owner residence/jurisdiction is **never** inferred by assistants (`01_ALPACA_APPLICABLE_AGREEMENT_AUDIT.md §4`). | Owner must independently verify whether any Alpaca Brokerage / `Basic` T&Cs U.S.-resident condition applies to their actual account agreement and confirm eligibility before authorizing persistent storage or pilot launch. |
| **Financial & Compliance Exposure (`Misclassification`)** | `MSA §8(c)`: **5-business-day notice** obligation on any status/intended-use change. `MSA §8(d)` & `§11(g)` & `§18(a)(v)`: Reclassification + retroactive Third-Party Fees + indemnity for unauthorized/misclassified use. | **`CONTRACTUAL REQUIREMENT`** *(Active whenever `MSA` or SRO flow-down governs)*. | Preserved as mandatory compliance gate before O-2 approval (`O2_OWNER_APPROVAL_REQUIRED.md #4`). |

---

## 3. Verification Conclusion

- **`R3-01` Status:** **`BLOCKED` (`OWNER_DECISION_REQUIRED`)** — Account-specific `Customer Agreement` and `Basic Product T&Cs` are absent from the repo.
- **`R3-13` Status:** **`UNKNOWN` (`OWNER_INPUT_REQUIRED`)** — Free `Basic` plan entitlement (`HTTP 200` on `2016`/`2017`/`2025` SIP) does **not** establish Non-Professional eligibility or U.S.-resident/jurisdiction compliance.
