# O-2 Storage Model Evaluation & Decision Record (`PROPOSED — NOT APPROVED`)

**Current Enforceable State (`VERIFIED FACT`):** `O2-AUTH-2026-12-11-ALPACA-BASIC-V1` -> `owner_approval_status = "PENDING"`, `storage_rights = "NOT_CONFIRMED"`. Both Option A and Option B are currently **`BLOCKED`** pending Owner/provider evidence.

---

## 1. Non-Equivalence Invariant (`VERIFIED FACT`)

- Successful `HTTP 200` historical `SIP` retrieval (`seq=1` `2025-06-02`, `seq=3` `2016-01-04`, `seq=4` `2017-11-20`) proves **API retrieval entitlement (`G6` technical scope) ONLY**.
- It does **NOT** establish local persistent storage rights, Non-Display clearance under `MSA §9(c)`, or post-termination retention rights under `O-2`. `alpaca_adapter.py`, `policy.py`, `o2_authorization.py`, `IngestionStore`, and `pilot_o2_cli.py` continue to refuse persistent writes fail closed (`LicenceError`).

---

## 2. Option A — Active-Subscription Storage with 5-Business-Day Termination Deletion

*(Target policy string in `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json`: `"ACTIVE_SUBSCRIPTION_WITH_5BD_TERMINATION_DELETE"`)*

| Evaluation Dimension | Archived Clause & Evidence Tag | Current Assessment |
|---|---|---|
| **Active-Subscription Local Storage** | **`CONTRACTUAL REQUIREMENT` / `UNKNOWN`:** `MSA §6(b)(i)` grants a revocable license *"during the applicable Subscription Term"* (`Personal, Non-Commercial` for individuals), and `§20(d)` explicitly presupposes *"stored and historical copies"* exist prior to termination (`02_STORAGE_RETENTION_PERMISSION_CLOSEOUT.md`: R6-14 warns `§20(d)` is not an affirmative grant). Actual `Basic Product T&Cs` / `Customer Agreement` (`R3-01`) are missing. | **Conditionally supportable ONLY after resolving `R3-01` & `R3-13`:** Archived texts contain no clause barring private active-term storage, **but** Option A still requires Owner verification that governing `Brokerage Customer Agreement` / `Basic Product T&Cs` do not restrict local caching. |
| **Personal vs Commercial Use** | **`CONTRACTUAL REQUIREMENT` & `OWNER-CONFIRMED`:** `MSA §6(b)(i)`, `Alpaca T&Cs L57–62`, `NASDAQ GSA §12`. | Project is strictly personal, non-commercial research with `redistribution_allowed=false` (`O2_AUTH` Criterion 15). **Supported** subject to `R3-13` Non-Professional eligibility confirmation. |
| **Internal ML Research (`G8` / `MSA §9(i)`)** | **`OWNER-CONFIRMED`** (`02_G8_OWNER_ML_DECISION_RECORD.md`) vs **`CONTRACTUAL REQUIREMENT`** (`MSA §9(i)` restricts AI/ML evaluation/training unless permitted by Product T&Cs/Order Form). | Owner cleared `G8` as non-blocking internally (`SOURCE REFERENCE TO BE ATTACHED`), while `R3-01` / provider clarification draft still seeks `Basic Product T&Cs` attachment to avoid `§9(i)` ambiguity if `MSA` governs. |
| **Non-Display Use (`MSA §9(c)`)** | **`CONTRACTUAL REQUIREMENT` / `BLOCKED`:** `MSA §1` defines `"Non-Display Use"` as automated processing/analytics/AI Tool use; `§9(c)` restricts any use not declared in an Order Form (`R6-01`). | **BLOCKED until `OD-AGREEMENT` / provider clarification confirms** whether `Brokerage Agreements` or `Basic Product T&Cs` exempt personal research Non-Display Use without a separate Order Form. |
| **Backups, Replicas & Reconstructible Features** | **`CONTRACTUAL REQUIREMENT`:** `MSA §1` defines `"Market Data"` to include any derived data *"that can be used to identify, recalculate, reverse engineer or decompile ... or create a substitute"*. `§20(d)` requires deleting all affected Market Data *"in your possession or control (including stored and historical copies)"* within **5 business days** of termination and certifying deletion on request. | All `raw/`, `normalized/ingestion.sqlite3`, `checkpoints/`, backups, and reconstructible feature caches under `E:\trading-bot\pilot_storage_o2_pending` are **isolated under one root** so they can be purged cleanly within 5 business days (`02_STORAGE_RETENTION_PERMISSION_CLOSEOUT.md §3`). |
| **Compliance Metadata (`MSA §10(c)`)** | **`CONTRACTUAL REQUIREMENT`:** Keep compliance records (systems receiving data, Display/Non-Display records) *"for at least 3 years after the activity to which they relate."* | Run manifests (`run_manifests/`), budget ledgers (`_pilot_budget/`), and gate state contain counts/hashes/timestamps only (zero OHLCV) and are preserved across any §20(d) data purge (`§3`). |

**Option A Conclusion:** **`BLOCKED (GOVERNANCE PREREQUISITES)`** — Most viable path for the bounded `<= 25 MiB` Stage A pilot, **provided** Owner first closes `R3-01` (`Customer Agreement` + `Basic Product T&Cs` / Alpaca clarification confirming no `§9(c)` / active-storage bar), `R3-13` (subscriber eligibility), G8 source attachment, `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.*` sign-off + `.sha256`, and `OWNER-AUTH-...`.

---

## 3. Option B — Indefinite Post-Termination Retention

*(Target policy string in `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json`: `"INDEFINITE_PROVIDER_CONFIRMED"`)*

| Evaluation Dimension | Archived Clause & Evidence Tag | Current Assessment |
|---|---|---|
| **Contractual Basis for Post-Termination Retention** | **`CONTRACTUAL REQUIREMENT` / `BLOCKED`:** Archived `MSA §20(d)` explicitly ends all rights on termination and mandates deleting all stored and historical `Market Data` copies within **5 business days**. `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json` has `provider_permission_ref = null` and `retention_scope_status = "PERMISSION_REQUIRED"`. Code (`o2_authorization.py:803–818`) hard-refuses `INDEFINITE_PROVIDER_CONFIRMED` without a valid `provider_permission_ref` and `retention_scope_status == "CONFIRMED"`. | **NOT ESTABLISHED (`PROHIBITED` today).** Requires either an executed `Brokerage` / `Product T&Cs` document proving no post-termination deletion applies, OR explicit written Alpaca permission (`provider_permission_ref`). |
| **Reconstructible Features vs `Customer Output`** | **`CONTRACTUAL REQUIREMENT`:** `MSA §20(d)` exempts **`Customer Output`** ONLY (`§1`: outputs that *"do not contain Market Data and cannot be used to identify, recalculate, reverse engineer or substitute for Market Data"*). | `Customer Output` exemption does **NOT** authorize keeping raw bars, adjusted OHLCV, or reconstructible bar-level ML features after subscription termination. |

**Option B Conclusion:** **`BLOCKED / UNAUTHORIZED`** — **Cannot be selected** without written Alpaca provider permission (`provider_permission_ref`) or governing contract texts expressly authorizing post-termination retention of raw Market Data.

---

## 4. Proposed Decision Path (`PROPOSED DECISION` — Not Issued)

1. Owner submits [`O2_PROVIDER_CLARIFICATION_DRAFT.md`](./O2_PROVIDER_CLARIFICATION_DRAFT.md) manually (or archives the governing `Alpaca Brokerage Customer Agreement` & `Basic Market Data Product T&Cs` directly from the Owner's account documentation).
2. If those documents establish personal active-subscription pilot research + storage without conflict (or subject to `MSA §20(d)` purge on account close), select **Option A** (`ACTIVE_SUBSCRIPTION_WITH_5BD_TERMINATION_DELETE`), complete `O2_OWNER_APPROVAL_REQUIRED.md`, keep **Option B** closed unless Alpaca grants written indefinite permission, and then proceed to `G6` and `G12` sign-off.
