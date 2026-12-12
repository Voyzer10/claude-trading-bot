# G6 Bounded-Pilot Entitlement Decision Proposal (PROPOSED — NOT ISSUED)

**Status:** `TECHNICAL EVIDENCE COMPLETE / OWNER SIGN-OFF PENDING (UNISSUED)`  
**Proposed `--g6-ref`:** `A1-2026-12-12-SIP-2016-2017-2025` *(Proposal only — not yet issued or approved; do not insert into O-2 or pilot launch configs without explicit Owner sign-off)*  
**Evidence Log:** [`G6_A1_ENTITLEMENT_EVIDENCE.jsonl`](./G6_A1_ENTITLEMENT_EVIDENCE.jsonl) (`4` records, head SHA-256 `dbf12e70b8d7fc2251ebb38ed4f527dff40f14aa586de678a470e4a5d88de8bc`, file SHA-256 `0d589e69bfe2a55b37a040edb63224d211c189553289da6c02d933497b8e85f5`)  
**Integrity Manifest:** [`G6_A1_ENTITLEMENT_EVIDENCE.sha256`](./G6_A1_ENTITLEMENT_EVIDENCE.sha256)

---

## 1. Verified Technical Evidence Summary (`seq=1..4`, Memory-Only, 0 Stored Prices)

| Seq | Probe / Window | Target Window UTC & `asof` | Outcome & HTTP | Returned Bars | Request ID & Safe Headers | Timestamp (`executed_utc`) |
|---|---|---|---|---|---|---|
| **1 + 2** | A1 `2025` (`a1_entitlement_probe.py`) | `AAPL` `2025-06-02T13:30Z..13:55Z` (`asof=2025-06-02`) | `SIP_ENTITLEMENT_CONFIRMED` (`HTTP 200`, `1` req) | `5` | `8b7a24281e08d089473fb3c9247a1dc1`; `Limit=200`, `Rem=199` *(via seq 2 correction)* | `null` *(not captured in original terminal output; never fabricated)* |
| **3** | W1 `2016` (`g6_depth_probe_2016.py`) | `AAPL` `2016-01-04T14:30Z..14:55Z` (`asof=2016-01-04`) | `DEPTH_2016_CONFIRMED` (`HTTP 200`, `1` req) | `5` | `c848ff73d9dd5add8c47fc6eb5a52b00`; `Limit=200`, `Rem=199`, `Reset=1797070130` | `2026-12-12T10:08:44.834757+00:00` |
| **4** | W2 `2017` (`g6_depth_probe_2017.py`) | `AAPL` `2017-11-20T14:30Z..14:55Z` (`asof=2017-11-20`) | `DEPTH_2017_CONFIRMED` (`HTTP 200`, `1` req) | `5` | `c0ea735ffa3081bafae692587f3335d1`; `Limit=200`, `Rem=199`, `Reset=1797071523` | `2026-12-12T10:31:57.718348+00:00` |

---

## 2. Explicit Scope Inclusions & Exclusions

### Covered Scope (Supported by `seq=1..4`)
- Historical `GET /v2/stocks/bars` (`data.alpaca.markets`, `feed=sip`, `timeframe=5Min`, `adjustment=raw`) access on the configured Alpaca Paper/Basic account.
- Bounded `AAPL` 5-bar regular-session spot checks in `2016` (`2016-01-04`, `W1_2016Q1`), `2017` (`2017-11-20`, `W2_2017NOV`), and `2025` (`2025-06-02`).
- Observed `/v2/stocks/bars` server rate-limit headers (`X-RateLimit-Limit: 200`, `Remaining: 199`).

### Explicitly Excluded (Not Established by `seq=1..4`)
- Complete continuous historical `2016–2017` or `2016–2019` market-data coverage or bar completeness.
- Full `2016–2019` exchange-wide NASDAQ/NYSE security universe coverage (`G4` remains `UNKNOWN`).
- ADR and delisted security coverage or identities (`G5` remains `UNKNOWN`; pilot slots 5–6 remain unfilled).
- `O-2` local storage & retention permission (`O2-AUTH-2026-12-11-ALPACA-BASIC-V1` remains `PENDING` / `NOT_CONFIRMED`).
- `G12` bounded pilot launch approval (`NOT AUTHORIZED`).
- Authorization for bulk or full historical downloads.

---

## 3. Explicit Owner Decision Required to Issue `--g6-ref`

1. Confirm in writing whether to adopt `A1-2026-12-12-SIP-2016-2017-2025` as the official G6 entitlement reference **strictly bounded** to Stage A pilot scope above.
2. Explicitly accept the missing `executed_utc: null` timestamp on A1 `seq=1` (`8b7a24281e08d089473fb3c9247a1dc1`), supplemented by exact UTC timestamps on `seq=3` (`2016-01-04`) and `seq=4` (`2017-11-20`).
3. Keep `G4` (PIT universe) and `G5` (ADR/delisted) marked `UNKNOWN`.
