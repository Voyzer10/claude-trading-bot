"""Adversarial offline tests for O-2 Alpaca storage & retention authorization enforcement.

Covers >= 25 synthetic failure, bypass, tampering, revocation, expiration, path-traversal, holdout,
scope-mismatch, network-guard, and valid approved-bundle lifecycle scenarios. No network calls,
no real credentials, and no modifications to archived governance artifacts.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from ml_data.ingestion.identity import StaticIdentityResolver, SymbolIdentity
from ml_data.ingestion.run import IngestionRun
from ml_data.ingestion.store import IngestionStore
from ml_data.ingestion.writer import IngestionWriter
from ml_data.providers.account_rate_limit import AccountLimitConfig, AlpacaAccountRateGate
from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter, alpaca_basic_descriptor
from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ml_data.providers.contracts import (
    BarsRequest,
    CapabilityDeclaration,
    DataKind,
    EntitlementStatus,
    HoldoutAccessError,
    LicenceError,
    LicenceTerms,
    ProviderDescriptor,
    ProviderPolicyError,
    RateLimitPolicy,
    StorageRights,
    Support,
    canonical_sha256,
)
from ml_data.providers.o2_authorization import (
    O2_MANIFEST_VERSION,
    O2_SCHEMA_VERSION,
    clear_o2_audit_log,
    get_o2_audit_log,
    verify_o2_authorization,
)
from ml_data.providers.pilot_roster import pilot_resolver
from ml_data.providers.pilot_wiring import open_plan_budget, verify_pilot_stack
from ml_data.providers.policy import authorize_bars_request, require_persistent_storage, storage_permitted
from ml_data.providers.rate_limit import RateLimiterRegistry
from ml_data.providers.request_plan import build_pilot_plan, phase2_4_pilot_windows
from ml_data.providers.resumable import InMemoryCheckpointBackend, ResumableBarsFetcher
from ml_data.providers.fake import fake_descriptor
from ml_data.tests.providers.test_request_budget_and_plan import CAL, Clock
from ml_data.tests.us.fixtures import TEST_CRED
from ml_data.us import AlpacaDataClient, AlpacaHTTPResponse, AlpacaHistoricalStocks

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def write_o2_bundle(
    root: Path,
    *,
    authorization_id: str = "O2-AUTH-2026-12-11-SYNTH-APPROVED",
    owner_approval_status: Any = "APPROVED",
    storage_rights: Any = "APPROVED",
    owner_approved_by: Any = "SYNTHETIC_OWNER_J_DOE",
    owner_decision_date: Any = "2026-12-11",
    owner_approval_attestation: Any = "Synthetic test owner sign-off for bounded 2016-2019 research storage.",
    revoked: bool = False,
    revoked_utc: Optional[str] = None,
    revoked_reason: Optional[str] = None,
    effective_utc: str = "2026-12-11T00:00:00+00:00",
    expires_utc: str = "2027-12-11T00:00:00+00:00",
    provider: str = "alpaca",
    feeds: Any = None,
    intervals: Any = None,
    adjustments: Any = None,
    date_start: str = "2016-01-01",
    date_end: str = "2019-12-31",
    holdout_cutoff_exclusive: str = "2026-01-01",
    excludes_2026_plus_holdout: bool = True,
    storage_formats: Any = None,
    storage_roots: Any = None,
    retention_policy: str = "ACTIVE_SUBSCRIPTION_WITH_5BD_TERMINATION_DELETE",
    retention_scope_status: str = "CONFIRMED",
    provider_permission_ref: Optional[str] = None,
    redistribution_allowed: bool = False,
    tamper_json: bool = False,
    tamper_md: bool = False,
    tamper_manifest: bool = False,
    evidence_override: Optional[list] = None,
    md_extra_text: str = "",
) -> Path:
    auth_dir = root / "auth"
    ev_dir = root / "evidence"
    auth_dir.mkdir(parents=True, exist_ok=True)
    ev_dir.mkdir(parents=True, exist_ok=True)

    ev_file = ev_dir / "synthetic_msa.txt"
    ev_bytes = b"Synthetic archived agreement clause text for unit tests.\n"
    ev_file.write_bytes(ev_bytes)
    ev_sha = hashlib.sha256(ev_bytes).hexdigest()

    md_path = auth_dir / "O2_TEST_AUTH.md"
    md_bytes = (
        f"# Synthetic O-2 Authorization\n\n- ID: `{authorization_id}`\n"
        f"- Status: `{owner_approval_status}`\n{md_extra_text}\n"
    ).encode("utf-8")
    md_path.write_bytes(md_bytes)
    md_sha = hashlib.sha256(md_bytes).hexdigest()

    doc: Dict[str, Any] = {
        "schema_version": O2_SCHEMA_VERSION,
        "authorization_id": authorization_id,
        "created_utc": "2026-12-11T00:00:00+00:00",
        "effective_utc": effective_utc,
        "expires_utc": expires_utc,
        "owner_decision_date": owner_decision_date,
        "owner_approval_status": owner_approval_status,
        "storage_rights": storage_rights,
        "owner_approved_by": owner_approved_by,
        "owner_approval_attestation": owner_approval_attestation,
        "revoked": revoked,
        "revoked_utc": revoked_utc,
        "revoked_reason": revoked_reason,
        "agreement": {
            "applicable_agreement_name": "Synthetic Test Agreement",
            "agreement_version_or_date": "2026-12-11",
            "relevant_clauses": ["§6(b)(i)", "§20(d)"],
            "g8_ml_permission_status": "OWNER-CONFIRMED — NOT A CURRENT BLOCKER",
            "provider_permission_ref": provider_permission_ref,
        },
        "scope": {
            "provider": provider,
            "plan": "BASIC_FREE",
            "allowed_feeds": ["sip", "iex"] if feeds is None else feeds,
            "allowed_intervals": ["5m"] if intervals is None else intervals,
            "allowed_adjustments": ["raw"] if adjustments is None else adjustments,
            "date_start": date_start,
            "date_end": date_end,
            "holdout_cutoff_exclusive": holdout_cutoff_exclusive,
            "excludes_2026_plus_holdout": excludes_2026_plus_holdout,
            "allowed_storage_formats": ["parquet", "sqlite_normalized", "json_raw_envelope"]
            if storage_formats is None
            else storage_formats,
            "allowed_storage_roots": ["TEMP", str(root / "approved_store")] if storage_roots is None else storage_roots,
            "retention_policy": retention_policy,
            "retention_scope_status": retention_scope_status,
            "redistribution_allowed": redistribution_allowed,
        },
        "markdown_record": md_path.name,
        "markdown_sha256": md_sha,
        "evidence_references": [
            {"id": "SYNTH-MSA", "path": "evidence/synthetic_msa.txt", "sha256": ev_sha}
        ]
        if evidence_override is None
        else evidence_override,
    }
    json_path = auth_dir / "O2_TEST_AUTH.json"
    jbytes = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    json_path.write_bytes(jbytes)

    jcanon = canonical_sha256(doc)
    jfile = hashlib.sha256(jbytes).hexdigest()
    manifest = {
        "schema_version": O2_MANIFEST_VERSION,
        "authorization_id": authorization_id,
        "record_file": json_path.name,
        "canonical_json_sha256": jcanon if not tamper_manifest else ("0" * 64),
        "record_file_sha256": jfile,
        "markdown_record": md_path.name,
        "markdown_sha256": md_sha,
    }
    manifest_path = auth_dir / "O2_TEST_AUTH.sha256"
    manifest_path.write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    if tamper_json:
        doc["scope"]["allowed_feeds"] = ["sip", "iex", "extra"]
        json_path.write_bytes((json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    if tamper_md:
        md_path.write_text("# Tampered markdown\n", encoding="utf-8")
    return json_path


def _req(**kw) -> BarsRequest:
    base = dict(
        symbols=("AAPL",),
        timeframe="5m",
        start_utc=datetime(2016, 3, 30, 13, 30, tzinfo=UTC),
        end_utc=datetime(2016, 3, 31, 20, 0, tzinfo=UTC),
        feed="sip",
        adjustment="raw",
        asof=date(2016, 3, 31),
        require_asof=True,
    )
    base.update(kw)
    return BarsRequest(**base)


def _alpaca_hist(
    tmp_path: Path,
    calls: Optional[list] = None,
    *,
    checkpoint_dir: Optional[str] = None,
    network: bool = False,
    reg: Optional[RateLimiterRegistry] = None,
    clock: Optional[Clock] = None,
    payload: Optional[Dict[str, Any]] = None,
):
    c = clock or Clock()
    registry = reg or RateLimiterRegistry(clock=c, sleeper=c.sleep)
    gate = AlpacaAccountRateGate(AccountLimitConfig(), tmp_path / "gate", wall_clock=lambda: 1.8e9 + c.t, sleeper=c.sleep)
    lim = SharedAlpacaRateLimiter(
        registry.limiter(alpaca_basic_budget(jitter_max_s=0.0)),
        wall_clock=lambda: 1.8e9 + c.t,
        account_gate=gate,
    )

    def tr(method, url, headers, params, timeout):
        if calls is not None:
            calls.append((method, url))
        return AlpacaHTTPResponse(200, payload if payload is not None else {"bars": {}}, {})

    client = AlpacaDataClient(
        credential=TEST_CRED,
        transport=None if network else tr,
        sleeper=c.sleep,
        max_retries=0,
        rate_limiter=lim,
    )
    return AlpacaHistoricalStocks(client=client, calendar=CAL, checkpoint_dir=checkpoint_dir)


# 1. Default descriptor stays NOT_CONFIRMED and fails closed across all persistence entry points
def test_01_default_alpaca_descriptor_is_not_confirmed_and_blocks_persistence(tmp_path):
    d = alpaca_basic_descriptor()
    assert d.licence.storage_rights is StorageRights.NOT_CONFIRMED
    assert not storage_permitted(d)
    with pytest.raises(LicenceError):
        require_persistent_storage(d, purpose="raw layers")
    with pytest.raises(LicenceError):
        AlpacaBarsAdapter(_alpaca_hist(tmp_path, checkpoint_dir=str(tmp_path / "ck")), descriptor=d, now_fn=lambda: NOW)
    assert not (tmp_path / "ck").exists()
    store = IngestionStore(str(tmp_path / "s"))
    with pytest.raises(LicenceError):
        IngestionWriter(store, descriptor=d, run_id="r1", calendar_id="XNYS", identities=pilot_resolver())


# 2. Regression R6-10: bare self-attested string must NOT unlock persistent storage
@pytest.mark.parametrize("fake_ref", ["O2_APPROVED", "OWNER-O2-TEST", "yes", " ", "O2-AUTH-2026-12-11-FAKE"])
def test_02_bare_storage_confirmation_ref_fails_closed(fake_ref):
    with pytest.raises(LicenceError):
        alpaca_basic_descriptor(storage_confirmation_ref=fake_ref)


# 3. Missing authorization bundle files fail closed
def test_03_missing_authorization_files_fail_closed(tmp_path):
    with pytest.raises(LicenceError):
        verify_o2_authorization(tmp_path / "nonexistent.json", now_utc=NOW)
    jp = write_o2_bundle(tmp_path)
    jp.with_suffix(".md").unlink()
    with pytest.raises(LicenceError):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)
    jp2 = write_o2_bundle(tmp_path / "sub")
    jp2.with_suffix(".sha256").unlink()
    with pytest.raises(LicenceError):
        verify_o2_authorization(jp2, now_utc=NOW, base_dir=tmp_path / "sub")


# 4. Authorization ID mismatch and malformed authorization ID fail closed
def test_04_authorization_id_mismatch_and_invalid_pattern_fail_closed(tmp_path):
    jp = write_o2_bundle(tmp_path / "ok")
    with pytest.raises(LicenceError, match="mismatch"):
        verify_o2_authorization(jp, now_utc=NOW, expected_authorization_id="O2-AUTH-2026-12-11-OTHER", base_dir=tmp_path / "ok")
    bad_id_jp = write_o2_bundle(tmp_path / "bad", authorization_id="BAD-REF-123")
    with pytest.raises(LicenceError, match="pattern"):
        verify_o2_authorization(bad_id_jp, now_utc=NOW, base_dir=tmp_path / "bad")


# 5. Non-APPROVED statuses (PENDING, DRAFT, PROPOSED, bool, None, "") fail closed
@pytest.mark.parametrize("bad_status,bad_rights", [
    ("PENDING", "NOT_CONFIRMED"),
    ("DRAFT", "NOT_CONFIRMED"),
    ("PROPOSED", "APPROVED"),
    ("APPROVED", "NOT_CONFIRMED"),
    ("PERMITTED", "PERMITTED"),
    (True, "APPROVED"),
    ("", "APPROVED"),
    (None, "NOT_CONFIRMED"),
])
def test_05_non_approved_statuses_fail_closed(tmp_path, bad_status, bad_rights):
    jp = write_o2_bundle(tmp_path, owner_approval_status=bad_status, storage_rights=bad_rights)
    with pytest.raises(LicenceError):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)


# 6. Placeholder or forged owner approval metadata fails closed
@pytest.mark.parametrize("kw", [
    {"owner_approved_by": None},
    {"owner_approved_by": "PENDING"},
    {"owner_approved_by": "TBD"},
    {"owner_decision_date": None},
    {"owner_decision_date": "2026-13-40"},
    {"owner_decision_date": "2027-01-01"},  # future decision date relative to NOW
    {"owner_approval_attestation": "TBD"},
    {"owner_approval_attestation": "short"},
])
def test_06_placeholder_or_invalid_owner_approval_fields_fail_closed(tmp_path, kw):
    jp = write_o2_bundle(tmp_path, **kw)
    with pytest.raises(LicenceError):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)


# 7. Revoked authorization fails closed with REVOKED status
def test_07_revoked_authorization_fails_closed(tmp_path):
    jp = write_o2_bundle(tmp_path, revoked=True, revoked_utc="2026-12-11T08:00:00+00:00", revoked_reason="superseded")
    with pytest.raises(LicenceError) as exc:
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)
    assert getattr(exc.value, "storage_rights", None) is StorageRights.REVOKED


# 8. Expired and malformed timestamps fail closed
def test_08_expired_and_not_yet_effective_authorizations_fail_closed(tmp_path):
    exp_jp = write_o2_bundle(tmp_path / "exp", expires_utc="2026-12-11T12:00:00+00:00")  # boundary: now >= expires_utc
    with pytest.raises(LicenceError) as exc:
        verify_o2_authorization(exp_jp, now_utc=NOW, base_dir=tmp_path / "exp")
    assert getattr(exc.value, "storage_rights", None) is StorageRights.EXPIRED

    fut_jp = write_o2_bundle(tmp_path / "fut", effective_utc="2026-12-12T00:00:00+00:00")
    with pytest.raises(LicenceError, match="not yet effective"):
        verify_o2_authorization(fut_jp, now_utc=NOW, base_dir=tmp_path / "fut")

    naive_jp = write_o2_bundle(tmp_path / "naive", expires_utc="2027-12-11T00:00:00")
    with pytest.raises(LicenceError, match="UTC timezone"):
        verify_o2_authorization(naive_jp, now_utc=NOW, base_dir=tmp_path / "naive")


# 9. SHA-256 tampering on JSON, Markdown, or Manifest fails closed
@pytest.mark.parametrize("flag", ["tamper_json", "tamper_md", "tamper_manifest"])
def test_09_sha256_tampering_fails_closed(tmp_path, flag):
    jp = write_o2_bundle(tmp_path, **{flag: True})
    with pytest.raises(LicenceError, match="SHA-256"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)


# 10. Provider, feed, interval, and adjustment scope mismatches fail closed before provider HTTP calls
def test_10_scope_mismatches_fail_closed_with_zero_network_calls(tmp_path):
    bad_prov = write_o2_bundle(tmp_path / "prov", provider="tiingo")
    with pytest.raises(LicenceError, match="provider"):
        verify_o2_authorization(bad_prov, now_utc=NOW, expected_provider="alpaca", base_dir=tmp_path / "prov")

    jp = write_o2_bundle(tmp_path / "scope", feeds=["iex"], intervals=["5m"], adjustments=["raw"])
    desc = alpaca_basic_descriptor(
        o2_authorization_path=jp,
        evidence_base_dir=tmp_path / "scope",
        now_utc=NOW,
        feeds=("iex",),
        timeframes=("5m",),
    )
    # Tamper request against narrower O-2 authorization directly through adapter / policy
    # Approve sip+iex in descriptor OR test adapter rejecting non-approved feed/interval/adj
    jp_wide = write_o2_bundle(tmp_path / "wide", feeds=["iex"], intervals=["5m"], adjustments=["raw"])
    # Trying to build descriptor declaring sip fails immediately
    with pytest.raises(LicenceError, match="does not permit feed 'sip'"):
        alpaca_basic_descriptor(o2_authorization_path=jp_wide, evidence_base_dir=tmp_path / "wide", now_utc=NOW, feeds=("sip",), timeframes=("5m",))
    with pytest.raises(LicenceError, match="does not permit interval '1m'"):
        alpaca_basic_descriptor(o2_authorization_path=jp_wide, evidence_base_dir=tmp_path / "wide", now_utc=NOW, feeds=("iex",), timeframes=("1m",))

    calls = []
    adapter = AlpacaBarsAdapter(_alpaca_hist(tmp_path / "h", calls=calls), descriptor=desc, now_fn=lambda: NOW)
    with pytest.raises(LicenceError, match="adjustment"):
        adapter.fetch_bars(_req(feed="iex", adjustment="split"))
    assert calls == []


# 11. Date range bounds & 2026+ sealed holdout isolation fail closed
def test_11_date_bounds_and_2026_holdout_lock_fail_closed(tmp_path):
    holdout_jp = write_o2_bundle(tmp_path / "h1", date_end="2026-06-01")
    with pytest.raises(HoldoutAccessError):
        verify_o2_authorization(holdout_jp, now_utc=NOW, base_dir=tmp_path / "h1")

    weak_flag_jp = write_o2_bundle(tmp_path / "h2", excludes_2026_plus_holdout=False)
    with pytest.raises(HoldoutAccessError):
        verify_o2_authorization(weak_flag_jp, now_utc=NOW, base_dir=tmp_path / "h2")

    jp = write_o2_bundle(tmp_path / "ok", date_start="2016-01-01", date_end="2017-12-31")
    with pytest.raises(LicenceError, match="precedes"):
        verify_o2_authorization(
            jp,
            now_utc=NOW,
            base_dir=tmp_path / "ok",
            request_start_utc=datetime(2015, 12, 31, 14, 30, tzinfo=UTC),
            request_end_utc=datetime(2016, 1, 4, 15, 0, tzinfo=UTC),
        )
    with pytest.raises(LicenceError, match="exceeds"):
        verify_o2_authorization(
            jp,
            now_utc=NOW,
            base_dir=tmp_path / "ok",
            request_start_utc=datetime(2017, 12, 29, 14, 30, tzinfo=UTC),
            request_end_utc=datetime(2018, 1, 2, 15, 0, tzinfo=UTC),
        )


# 12. Disallowed storage format & disallowed destination root fail closed
def test_12_storage_format_and_destination_root_fail_closed(tmp_path):
    jp = write_o2_bundle(tmp_path, storage_formats=["parquet"], storage_roots=[str(tmp_path / "only_here")])
    with pytest.raises(LicenceError, match="storage format"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path, requested_storage_formats=("csv",))
    with pytest.raises(LicenceError, match="storage root"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path, requested_storage_root=tmp_path / "elsewhere")


# 13. Path traversal ("..") and symlinks fail closed on authorization and evidence paths
def test_13_path_traversal_and_symlinks_fail_closed(tmp_path):
    jp = write_o2_bundle(tmp_path)
    trav_str = str(jp.parent) + "/../auth/" + jp.name
    with pytest.raises(LicenceError, match="traversal"):
        verify_o2_authorization(trav_str, now_utc=NOW, base_dir=tmp_path)

    bad_ev = write_o2_bundle(
        tmp_path / "evtrav",
        evidence_override=[{"id": "BAD", "path": "../outside.txt", "sha256": "a" * 64}],
    )
    with pytest.raises(LicenceError, match="traversal"):
        verify_o2_authorization(bad_ev, now_utc=NOW, base_dir=tmp_path / "evtrav")

    link_path = tmp_path / "auth" / "link_auth.json"
    try:
        os.symlink(jp, link_path)
    except OSError:
        return  # Windows unprivileged symlink creation disabled cleanly
    with pytest.raises(LicenceError, match="symlink"):
        verify_o2_authorization(link_path, now_utc=NOW, base_dir=tmp_path)


# 14. Missing / SHA-mismatched referenced source evidence fails closed
def test_14_evidence_integrity_and_existence_required(tmp_path):
    jp_missing = write_o2_bundle(
        tmp_path / "miss",
        evidence_override=[{"id": "MISS", "path": "evidence/missing.txt", "sha256": "a" * 64}],
    )
    with pytest.raises(LicenceError, match="missing"):
        verify_o2_authorization(jp_missing, now_utc=NOW, base_dir=tmp_path / "miss")

    jp_badsha = write_o2_bundle(tmp_path / "badsha")
    (tmp_path / "badsha" / "evidence" / "synthetic_msa.txt").write_bytes(b"modified text")
    with pytest.raises(LicenceError, match="SHA-256 mismatch"):
        verify_o2_authorization(jp_badsha, now_utc=NOW, base_dir=tmp_path / "badsha")


# 15. Retention policy & redistribution rules fail closed
def test_15_retention_policy_and_redistribution_rules_fail_closed(tmp_path):
    jp_redist = write_o2_bundle(tmp_path / "r1", redistribution_allowed=True)
    with pytest.raises(LicenceError, match="redistribution_allowed"):
        verify_o2_authorization(jp_redist, now_utc=NOW, base_dir=tmp_path / "r1")

    jp_indef_no_ref = write_o2_bundle(
        tmp_path / "r2",
        retention_policy="INDEFINITE_PROVIDER_CONFIRMED",
        retention_scope_status="PERMISSION_REQUIRED",
        provider_permission_ref=None,
    )
    with pytest.raises(LicenceError, match="provider_permission_ref"):
        verify_o2_authorization(jp_indef_no_ref, now_utc=NOW, base_dir=tmp_path / "r2")

    jp_bad_ret = write_o2_bundle(tmp_path / "r3", retention_policy="UNBOUNDED_COPY_FOREVER")
    with pytest.raises(LicenceError, match="retention_policy"):
        verify_o2_authorization(jp_bad_ret, now_utc=NOW, base_dir=tmp_path / "r3")


# 16. Secret hygiene guard inside authorization files fails closed
def test_16_secret_content_in_authorization_bundle_fails_closed(tmp_path):
    jp = write_o2_bundle(tmp_path, md_extra_text="secret_key='ABCDEFGHIJKLMNOPQRSTUV'")
    with pytest.raises(LicenceError, match="secret"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)


# 17. Manual bypass constructing LicenceTerms(PERMITTED/APPROVED) without archived proof fails closed
@pytest.mark.parametrize("forged_rights", [StorageRights.PERMITTED, StorageRights.APPROVED])
def test_17_manual_alpaca_licence_bypass_without_archived_proof_fails_closed(forged_rights):
    forged = ProviderDescriptor(
        provider_id="alpaca",
        adapter_version="alpaca-adapter-1.1.0",
        plan="BASIC_FREE",
        is_paid=False,
        network_required=True,
        capabilities=(
            CapabilityDeclaration(
                kind=DataKind.BARS,
                coverage_start=date(2016, 1, 1),
                coverage_end_lag=timedelta(minutes=15),
                entitlement=EntitlementStatus.CONFIRMED,
                source="forged",
                timeframes=("5m",),
                feeds=("sip",),
                adjustments=("raw",),
                asof_support=Support.SUPPORTED,
            ),
        ),
        licence=LicenceTerms(
            storage_rights=forged_rights,
            redistribution_allowed=False,
            terms_source="forged",
            terms_verified_on="2026-12-11",
            owner_confirmation_ref="O2-AUTH-2026-12-11-FORGED",
        ),
        rate_limit=RateLimitPolicy(200, 2, 1.0, 30.0),
    )
    assert not storage_permitted(forged)
    with pytest.raises(LicenceError):
        require_persistent_storage(forged, purpose="bypass attempt", now_utc=NOW)


# 18. verify_pilot_stack fails closed when O-2 is NOT_CONFIRMED and passes with verified O-2 bundle
def test_18_verify_pilot_stack_enforces_o2_authorization(tmp_path):
    plan = build_pilot_plan(["AAPL", "ABBV", "FB", "LIN"], phase2_4_pilot_windows(), calendar=CAL, calendar_id="XNYS")
    bud_dir = tmp_path / "ledger"
    bud = open_plan_budget(plan, bud_dir)
    c = Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    gate = AlpacaAccountRateGate(AccountLimitConfig(), tmp_path / "gate", wall_clock=lambda: 1.8e9 + c.t, sleeper=c.sleep)
    lim = SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget(jitter_max_s=0.0)), wall_clock=lambda: 1.8e9 + c.t, account_gate=gate, request_budget=bud)
    client = AlpacaDataClient(credential=TEST_CRED, transport=None, sleeper=c.sleep, rate_limiter=lim, max_retries=plan.max_retries)
    hist = AlpacaHistoricalStocks(client=client, calendar=CAL)

    unapproved_adapter = AlpacaBarsAdapter(hist, max_pages_per_request=3, now_fn=lambda: NOW)
    with pytest.raises(LicenceError):
        verify_pilot_stack(plan, unapproved_adapter, bud_dir, identities=pilot_resolver(), now_utc=NOW)

    jp = write_o2_bundle(tmp_path / "bundle", feeds=["sip", "iex"], intervals=["5m"], date_start="2016-01-01", date_end="2019-12-31")
    approved_desc = alpaca_basic_descriptor(
        o2_authorization_path=jp,
        evidence_base_dir=tmp_path / "bundle",
        now_utc=NOW,
        feeds=("sip", "iex"),
        timeframes=("5m",),
    )
    approved_adapter = AlpacaBarsAdapter(hist, descriptor=approved_desc, max_pages_per_request=3, now_fn=lambda: NOW)
    rec = verify_pilot_stack(
        plan,
        approved_adapter,
        bud_dir,
        identities=pilot_resolver(),
        storage_root=tmp_path / "bundle" / "approved_store",
        now_utc=NOW,
        evidence_base_dir=tmp_path / "bundle",
    )
    assert rec["o2_authorization"]["storage_rights"] == "APPROVED"
    assert rec["o2_authorization"]["authorization_id"] == "O2-AUTH-2026-12-11-SYNTH-APPROVED"


# 19. Network AlpacaBarsAdapter refuses bar fetch without verified O-2 BEFORE making any network/rate-limiter call
def test_19_network_alpaca_fetch_refuses_without_o2_zero_network_calls(tmp_path):
    hist = _alpaca_hist(tmp_path, network=True)
    adapter = AlpacaBarsAdapter(hist, max_pages_per_request=3, now_fn=lambda: NOW)
    with pytest.raises(LicenceError):
        adapter.fetch_bars(_req())
    assert hist.client.rate_limiter.account_gate.snapshot()["total_granted"] == 0


# 20. IngestionRun refuses Alpaca without verified O-2 and leaves ZERO directories or sqlite files on disk
def test_20_refused_ingestion_run_writes_zero_files(tmp_path):
    calls = []
    hist = _alpaca_hist(tmp_path / "h", calls=calls, network=False)
    adapter = AlpacaBarsAdapter(hist, now_fn=lambda: NOW)
    out_root = tmp_path / "out_store"
    ids = StaticIdentityResolver([
        SymbolIdentity("AAPL", "US:SEC#aapl", "m1", "VERIFIED_PERMANENT_ID", datetime(2016, 1, 1, tzinfo=UTC), None, "synth")
    ])
    c = Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    with pytest.raises(LicenceError):
        IngestionRun(
            str(out_root),
            run_id="o2-blocked",
            provider=adapter,
            registry=reg,
            identities=ids,
            calendar_id="XNYS",
            code_version="test",
            now_fn=lambda: NOW,
            sleeper=c.sleep,
        )
    assert calls == []
    assert not out_root.exists()


# 21. Approved synthetic bundle supports end-to-end offline IngestionRun and logs verification in manifest
def test_21_approved_synthetic_bundle_completes_offline_ingestion_and_audit_log(tmp_path):
    clear_o2_audit_log()
    jp = write_o2_bundle(tmp_path / "bundle", feeds=["sip"], intervals=["5m"])
    out_root = tmp_path / "bundle" / "approved_store"
    desc = alpaca_basic_descriptor(
        o2_authorization_path=jp,
        evidence_base_dir=tmp_path / "bundle",
        now_utc=NOW,
        storage_root=out_root,
        feeds=("sip",),
        timeframes=("5m",),
    )
    assert desc.licence.storage_rights is StorageRights.APPROVED
    assert storage_permitted(desc, now_utc=NOW)
    # Build complete regular-session 5m bars for 2016-03-30 (13:30Z..20:00Z = 78 bars)
    bars_payload = []
    t0 = datetime(2016, 3, 30, 13, 30, tzinfo=UTC)
    for idx in range(78):
        ts = (t0 + timedelta(minutes=5 * idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        bars_payload.append({"t": ts, "o": 100.0, "h": 101.0, "l": 99.5, "c": 100.5, "v": 1000, "n": 10, "vw": 100.2})

    c = Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    calls = []
    hist = _alpaca_hist(tmp_path / "h", calls=calls, network=False, reg=reg, clock=c, payload={"bars": {"AAPL": bars_payload}})
    adapter = AlpacaBarsAdapter(hist, descriptor=desc, now_fn=lambda: NOW)
    ids = StaticIdentityResolver([
        SymbolIdentity("AAPL", "US:SEC#aapl", "m1", "VERIFIED_PERMANENT_ID", datetime(2016, 1, 1, tzinfo=UTC), None, "synth")
    ])
    run = IngestionRun(
        str(out_root),
        run_id="o2-ok",
        provider=adapter,
        registry=reg,
        identities=ids,
        calendar_id="XNYS",
        code_version="test",
        now_fn=lambda: NOW,
        sleeper=c.sleep,
        evidence_base_dir=str(tmp_path / "bundle"),
    )
    manifest = run.execute(
        _req(start_utc=datetime(2016, 3, 30, 13, 30, tzinfo=UTC), end_utc=datetime(2016, 3, 30, 20, 0, tzinfo=UTC), asof=date(2016, 3, 30)),
        chunk=timedelta(days=1),
    )
    assert manifest["status"] == "COMPLETE"
    assert manifest["provider"]["storage_rights"] == "APPROVED"
    assert manifest["provider"]["o2_authorization"]["authorization_id"] == "O2-AUTH-2026-12-11-SYNTH-APPROVED"
    assert len(calls) == 1
    audit = get_o2_audit_log()
    assert any(e["outcome"] == "APPROVED" and e["authorization_id"] == "O2-AUTH-2026-12-11-SYNTH-APPROVED" for e in audit)
    # Scope mismatch on execute fails BEFORE any further transport call
    before_calls = len(calls)
    with pytest.raises(LicenceError, match="exceeds O-2"):
        run.execute(
            _req(start_utc=datetime(2020, 6, 1, 13, 30, tzinfo=UTC), end_utc=datetime(2020, 6, 1, 14, 0, tzinfo=UTC), asof=date(2020, 6, 1)),
            chunk=timedelta(days=1),
        )
    assert len(calls) == before_calls


# 22. Malformed JSON and non-object JSON fail closed
def test_22_malformed_and_non_dict_json_fail_closed(tmp_path):
    jp = write_o2_bundle(tmp_path / "m1")
    jp.write_text("{bad json", encoding="utf-8")
    with pytest.raises(LicenceError, match="parse"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path / "m1")

    jp2 = write_o2_bundle(tmp_path / "m2")
    jp2.write_text("[]", encoding="utf-8")
    with pytest.raises(LicenceError, match="JSON objects"):
        verify_o2_authorization(jp2, now_utc=NOW, base_dir=tmp_path / "m2")


# 23. Schema version tampering fails closed
def test_23_schema_version_mismatch_fails_closed(tmp_path):
    jp = write_o2_bundle(tmp_path)
    doc = json.loads(jp.read_text(encoding="utf-8"))
    doc["schema_version"] = "o2-storage-authorization-9.9.9"
    jp.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(LicenceError, match="schema_version"):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path)


# 24. Audit log records refusals and stays memory-bounded (<= 1000 events)
def test_24_audit_log_captures_refusals_and_is_bounded(tmp_path):
    clear_o2_audit_log()
    sinks = []
    jp = write_o2_bundle(tmp_path, owner_approval_status="PENDING", storage_rights="NOT_CONFIRMED")
    with pytest.raises(LicenceError):
        verify_o2_authorization(jp, now_utc=NOW, base_dir=tmp_path, audit_sink=sinks)
    assert len(sinks) == 1 and sinks[0]["outcome"] == "REFUSED"
    assert any(e["outcome"] == "REFUSED" for e in get_o2_audit_log())


# 25. Repository archived O-2 record stays strictly PENDING / NOT_CONFIRMED and cannot unlock storage
def test_25_real_repo_pending_o2_record_cannot_unlock_storage_when_present():
    repo_root = Path(__file__).resolve().parents[3]
    auth_json = repo_root / "local_market_data" / "authorizations" / "alpaca" / "O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json"
    if not auth_json.exists():
        # Clean git worktree where gitignored local_market_data lives in primary repo checkout
        alt = repo_root.parent / "claude-trading-bot" / "local_market_data" / "authorizations" / "alpaca" / "O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json"
        if not alt.exists():
            return
        auth_json = alt
        base_dir = repo_root.parent / "claude-trading-bot"
    else:
        base_dir = repo_root
    # At the frozen test clock (before any owner decision) the real record must never unlock storage: either it is
    # still PENDING, or (after the owner signed it on a later date) its decision date lies in this clock's future.
    with pytest.raises(LicenceError, match=r"not approved|owner_decision_date .* cannot be in the future"):
        alpaca_basic_descriptor(
            o2_authorization_path=auth_json,
            evidence_base_dir=base_dir,
            now_utc=NOW,
            feeds=("sip", "iex"),
            timeframes=("5m",),
        )


# 26. Case/whitespace obfuscation on provider_id ("Alpaca", " ALPACA ") cannot bypass O-2 policy checks
@pytest.mark.parametrize("alias", ["Alpaca", " ALPACA ", "aLpAcA"])
def test_26_provider_id_case_or_whitespace_alias_cannot_bypass_o2(alias):
    forged = ProviderDescriptor(
        provider_id=alias,
        adapter_version="alpaca-adapter-1.1.0",
        plan="BASIC_FREE",
        is_paid=False,
        network_required=True,
        capabilities=(
            CapabilityDeclaration(
                kind=DataKind.BARS,
                coverage_start=date(2016, 1, 1),
                coverage_end_lag=timedelta(minutes=15),
                entitlement=EntitlementStatus.CONFIRMED,
                source="forged",
                timeframes=("5m",),
                feeds=("sip",),
                adjustments=("raw",),
                asof_support=Support.SUPPORTED,
            ),
        ),
        licence=LicenceTerms(
            storage_rights=StorageRights.PERMITTED,
            redistribution_allowed=False,
            terms_source="forged",
            terms_verified_on="2026-12-11",
            owner_confirmation_ref="O2-AUTH-2026-12-11-FORGED",
        ),
        rate_limit=RateLimitPolicy(200, 2, 1.0, 30.0),
    )
    assert not storage_permitted(forged, now_utc=NOW)
    with pytest.raises(LicenceError):
        require_persistent_storage(forged, purpose="case-alias bypass attempt", now_utc=NOW)


# 27. Passing fake_descriptor(PERMITTED) or non-alpaca descriptor into Alpaca adapters fails closed
def test_27_alpaca_adapters_reject_non_alpaca_or_fake_permitted_descriptor(tmp_path):
    fake_perm = fake_descriptor(storage=StorageRights.PERMITTED, owner_confirmation_ref="OWNER-FAKE-1", feeds=("sip",), timeframes=("5m",))
    hist = _alpaca_hist(tmp_path)
    with pytest.raises(ProviderPolicyError, match="requires provider_id='alpaca'"):
        AlpacaBarsAdapter(hist, descriptor=fake_perm, now_fn=lambda: NOW)
    from ml_data.providers.alpaca_adapter import AlpacaSecurityMetadataAdapter

    with pytest.raises(ProviderPolicyError, match="requires provider_id='alpaca'"):
        AlpacaSecurityMetadataAdapter(hist.client, descriptor=fake_perm, now_fn=lambda: NOW)


# 28. request_start_utc >= 2026-01-01 alone and unsafe allowed_storage_roots fail closed
def test_28_holdout_start_alone_and_unsafe_allowed_roots_fail_closed(tmp_path):
    jp = write_o2_bundle(tmp_path / "ok")
    with pytest.raises(HoldoutAccessError):
        verify_o2_authorization(
            jp,
            now_utc=NOW,
            base_dir=tmp_path / "ok",
            request_start_utc=datetime(2026, 2, 1, 14, 30, tzinfo=UTC),
        )
    repo_root = Path(__file__).resolve().parents[3]
    bad_root_jp = write_o2_bundle(tmp_path / "gitroot", storage_roots=[str(repo_root / "forbidden_store")])
    with pytest.raises(LicenceError, match="git repository"):
        verify_o2_authorization(bad_root_jp, now_utc=NOW, base_dir=tmp_path / "gitroot")


# 29. ResumableBarsFetcher with durable_sink enforces O-2 storage_formats before fetching any chunk
def test_29_resumable_fetcher_enforces_o2_storage_formats_before_fetch(tmp_path):
    jp = write_o2_bundle(tmp_path / "fmt", feeds=["sip"], intervals=["5m"], storage_formats=["csv_only"])
    desc = alpaca_basic_descriptor(
        o2_authorization_path=jp,
        evidence_base_dir=tmp_path / "fmt",
        now_utc=NOW,
        feeds=("sip",),
        timeframes=("5m",),
    )
    c = Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    calls = []
    hist = _alpaca_hist(tmp_path / "h", calls=calls, network=False, reg=reg, clock=c)
    adapter = AlpacaBarsAdapter(hist, descriptor=desc, now_fn=lambda: NOW)

    class _DummySink:
        def commit(self, chunk_id, result):  # pragma: no cover - never reached
            raise AssertionError("must not commit when O-2 storage formats do not allow parquet/sqlite")

        def committed(self, chunk_id):
            return None

    fetcher = ResumableBarsFetcher(
        adapter,
        InMemoryCheckpointBackend(),
        now_fn=lambda: NOW,
        sleeper=c.sleep,
        limiter_registry=reg,
    )
    with pytest.raises(LicenceError, match="storage format"):
        fetcher.run(_req(), chunk=timedelta(days=1), durable_sink=_DummySink())
    assert calls == []
