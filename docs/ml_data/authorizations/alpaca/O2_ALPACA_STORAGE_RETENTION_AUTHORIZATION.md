# O-2 Alpaca Storage & Retention Authorization Record

**Status:** `PENDING` (`StorageRights.NOT_CONFIRMED` — Fail Closed; Not Approved for Storage or Download)

---

## A. Authorization Identity

| Field | Value |
|---|---|
| `authorization_id` | `O2-AUTH-2026-12-11-ALPACA-BASIC-V1` |
| `schema_version` | `o2-storage-authorization-1.0.0` |
| `created_utc` | `2026-12-11T06:00:00+00:00` |
| `effective_utc` | `2026-12-11T06:00:00+00:00` |
| `expires_utc` | `2027-12-11T06:00:00+00:00` |
| `owner_decision_date` | `null` (`PENDING_OWNER_APPROVAL`) |
| `owner_approval_status` | `PENDING` |
| `storage_rights` | `NOT_CONFIRMED` |
| `owner_approved_by` | `null` (must not be pre-populated or forged) |
| `owner_approval_attestation` | `null` |
| `revoked` | `false` (`revoked_utc: null`, `revoked_reason: null`) |
| Applicable Alpaca Agreement | `UNRESOLVED (OD-AGREEMENT)`: `Alpaca Master Market Data Services User Agreement` (archived) vs `Alpaca Brokerage Customer Agreement` (NOT IN REPO) |
| Agreement Version / Date | `MSA Last Updated: Oct 19, 2026` (archived); `Alpaca Terms & Conditions` (archived, undated); `Basic Product T&Cs` / `Order Form` NOT IN REPO |
| Relevant Clauses | MSA `§1`, `§2(b)` (Brokerage agreement boundary), `§3(c)` / `§3(d)` (Order of Precedence & Most Restrictive Term), `§4` (Updates), `§6(b)(i)/(iii)`, `§6(c)`, `§7`, `§9(a)/(c)/(h)/(i)`, `§10(c)`, `§19`, `§20(d)`; Alpaca T&Cs (`Data Plans`, `Personal & Non-Commercial Usage`, `Content`, `Termination`); NASDAQ GSA v2013.1 (`§1`, `§2`, `§10`); NYSE Exhibit B 2013-03-04 (`§1`, `§5`, `§7`) |
| Evidence References | See machine-readable companion `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json` (`7` SHA-256-pinned repository files) |

---

## B. Preserved Owner Decisions (External to O-2 Storage Scope)

- **G8 ML Training & Evaluation Permission:** `OWNER-CONFIRMED — NOT A CURRENT BLOCKER`.
  - Owner confirmed that historical data acquisition is permitted under applicable account terms, intended internal ML model training and evaluation are permitted, and MSA `§9(i)` is not considered a blocker for intended internal ML use.
  - Governing source document attachment status: `OWNER-CONFIRMED — SOURCE REFERENCE TO BE ATTACHED` (Alpaca Brokerage Customer Agreement / applicable Product T&Cs / Order Form are not archived in this repository).
- **Important Governance Boundary:** Preserving G8 does **not** automatically resolve `O-2` indefinite local retention or `OD-AGREEMENT` / `Product T&Cs` storage terms.

---

## C. Covered Acquisition & Storage Scope

| Parameter | Bound Value |
|---|---|
| Provider | `alpaca` (`BASIC_FREE`) |
| Allowed Feeds | `["sip", "iex"]` (target historical pilot uses `sip`) |
| Allowed Intervals | `["5m"]` |
| Allowed Adjustments | `["raw"]` |
| Date Range | `2016-01-01` through `2019-12-31` |
| Holdout Boundary | Strictly `< 2026-01-01` (`excludes_2026_plus_holdout: true`) |
| Allowed Storage Formats | `["parquet", "sqlite_normalized", "json_raw_envelope"]` |
| Allowed Storage Destinations | `["TEMP", "E:/trading-bot/pilot_storage_o2_pending"]` (outside repository and outside frozen/2026+ archives) |
| Redistribution Allowed | `false` (prohibited by `MSA §6(b)(iii)`, `§9(a)`, `Alpaca T&Cs`, `NASDAQ GSA §1`, `NYSE Exhibit B §5`) |
| Use Scope | Private personal non-commercial internal research (`non_commercial_personal_research_only: true`, `ai_ml_internal_training_permitted_by_owner: true`) |

---

## D. Retention, Deletion, Backup & Post-Termination Policy

| Policy Dimension | Status & Clause Basis |
|---|---|
| Active Subscription Storage | Conditionally bounded (`MSA §6(b)(i)` personal non-commercial subscription-term license; `OD-AGREEMENT` and `Basic Product T&Cs` still unarchived) |
| Post-Termination Deletion Rule | Under archived `MSA §20(d)`, within **5 business days** of termination/cancellation, Customer must delete all affected Market Data in possession/control **(including stored and historical copies)** and certify deletion on request, **except `Customer Output`** and copies required by law. |
| Derived Data (`Customer Output` vs `Market Data`) | Under `MSA §1`, `§6(c)`, `§20(d)`: non-reconstructible models/signals/analyses (`Customer Output`) survive termination; raw bars, adjusted bars, or reconstructible features remain `"Market Data"` subject to 5-business-day deletion on termination unless an active Order Form / Product T&Cs / Brokerage Agreement / written Alpaca exception establishes otherwise. |
| Indefinite Long-Term Local Retention | **`PERMISSION_REQUIRED`** — Not established by archived `MSA §20(d)`. |
| Checkpoints & Provenance | Checkpoints (`checkpoints/`, no prices), audit manifests (`run_manifests/`), and usage compliance records (`MSA §10(c)`: retain compliance records at least **3 years**) contain metadata/hashes, not raw OHLCV prices. |
| Backups / DR Copies | Raw-market-data backups remain `"Market Data"` subject to deletion obligations on termination (`MSA §20(d)`) unless legally exempt; rollback isolation separates pilot storage root from repo and frozen archives. |

---

## E. Q1–Q7 O-2 Evidence Disposition Summary

1. **Q1 (Indefinite Storage on Local Machine):** `PERMISSION_REQUIRED` — `MSA §6(b)(i)` limits license to Subscription Term; `MSA §20(d)` requires deleting stored & historical Market Data within 5 business days of termination; `Product T&Cs` / `Customer Agreement` missing from repo.
2. **Q2 (Feed Differences: `iex` vs `sip` > 15m):** `UNKNOWN` / `PERMISSION_REQUIRED` — Feed-specific `Product T&Cs` & SIP plan rules not archived in repo; `MSA §7` subordinates use to applicable Third-Party Agreements.
3. **Q3 (Derived Data Retention & Deletion):** `PERMISSION_REQUIRED` (under MSA) — `Customer Output` exempt under `MSA §20(d)`, but reconstructible derived series/features remain `"Market Data"` subject to 5-business-day termination deletion unless written exemption/non-MSA terms apply.
4. **Q4 (No Redistribution / Private Research Only):** `CONFIRMED` (`MSA §6(b)(iii)`, `§9(a)`, `Alpaca T&Cs`, `NASDAQ GSA §1`, `NYSE Exhibit B §5`) and `OWNER-CONFIRMED`.
5. **Q5 (Corporate Actions `/v1beta1/corporate-actions` & `/v2/assets`):** `UNKNOWN` / `PERMISSION_REQUIRED` — Framework applies generally, but endpoint-specific `Product T&Cs` not archived (`/v2/assets` currently in-memory only).
6. **Q6 (Total History Volume Cap under Basic):** `UNKNOWN` — No explicit row/byte quota in archived contracts; `MSA §9(h)/§19(f)` and `Alpaca T&Cs` bar `"undue strain"` on infrastructure.
7. **Q7 (200 RPM Shared Limit & Pagination Counting):** `CONFIRMED` (client-side conservative enforcement `<= 100 RPM` across shared `AlpacaAccountRateGate` counting every request/retry/page); server-side Basic behavior `UNKNOWN` pending A1 (`A1` not run).

---

## F. Machine-Enforced Integrity & Escalation Artifacts

- Companion machine record: `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json`
- Integrity manifest: `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.sha256`
- Pending Owner Action: [`O2_OWNER_APPROVAL_REQUIRED.md`](./O2_OWNER_APPROVAL_REQUIRED.md)
- Unresolved Provider Retention Scope: [`O2_PROVIDER_PERMISSION_REQUIRED.md`](./O2_PROVIDER_PERMISSION_REQUIRED.md)

**Fail-Closed Enforcement Guarantee:** Because `owner_approval_status == "PENDING"`, `storage_rights == "NOT_CONFIRMED"`, and `provider_permission_ref == null`, the downloader MUST refuse any Alpaca persistent storage, checkpoint persistence with data, or ingestion execution referencing this record until valid approval + manifest verification exist.
