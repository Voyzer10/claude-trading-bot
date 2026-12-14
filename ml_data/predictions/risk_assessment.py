"""Risk-assessment contract v1.0.0: the boundary between an ML prediction and permission to trade.

This module defines and validates the RECORD a Risk Engine must produce. It is not a Risk Engine: it enforces no
live limits, sizes nothing and places nothing. Boundaries enforced here (fail closed):
  * A RiskAssessment references a prediction AND the exact content-addressed PredictionStateRecord it relied on;
    the prediction is never rewritten. The state is re-derived from the prediction and its evidence before use.
  * LONG/SHORT is not approval. NO_TRADE can never be approved (status NOT_APPLICABLE, always).
  * APPROVED needs: a LIVE_FAITHFUL, directional prediction, not expired AT THE ASSESSMENT TIME, with a VALID state
    evaluated no more than max_state_age_seconds before the assessment; calibrated probabilities; an AVAILABLE
    expected net R; authoritative Step 1 InstrumentRegistry/InstrumentSpecVersion verification; authoritative Step 2
    DataSnapshot/ChartSnapshotManifest verification; a calendar-verified session (exchange markets); a PASS for every
    hard control with fresh, version-matched, non-future-dated evidence; every failed soft check covered by an
    explicit, scoped, time-limited, in-force override.
  * Every LimitCheck carries typed evidence AND timestamped/source/version provenance; contradictory or stale
    evidence cannot approve.
  * Overrides can never target a hard control (kill switch, daily loss, position, exposure, restricted instrument).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from ._records import BOOL, DEC, DT, ENUM, INT, OPT, REC, SHA, STR, TUP, UTC, Record, _check, content_id
from .exceptions import PredictionContractError, RiskAssessmentContractError
from .prediction import (
    Direction,
    NetRStatus,
    Prediction,
    ProbabilityKind,
    SessionKind,
    UsageClass,
    canonical_calendar,
)
from .provenance import (
    InstrumentVerificationResult,
    VerificationStatus,
    verify_instrument_specification,
    verify_label_definition_provenance,
    verify_prediction_artifacts,
    verify_snapshot_provenance,
)
from .reason_codes import RiskRejectionCode as R, ValidationFailureCode as V
from .state import PredictionState, PredictionStateRecord, verify_prediction_state

RISK_ASSESSMENT_CONTRACT_VERSION = "1.0.0"
RISK_EVIDENCE_POLICY_VERSION = "1.0.0"
DEFAULT_EVIDENCE_VERSION = "1.0.0"
MAX_OVERRIDE_DURATION = timedelta(hours=8)
DEFAULT_MAX_STATE_AGE_SECONDS = 5
MAX_STATE_AGE_LIMIT_SECONDS = 60


class RiskStatus(str, Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"   # NO_TRADE: there is nothing to approve; never executable


class SessionVerification(str, Enum):
    VERIFIED = "VERIFIED"            # horizon session bounds match the Step 1 calendar's verified session/bounds
    NOT_REQUIRED = "NOT_REQUIRED"    # continuous (24/7) markets
    UNVERIFIED = "UNVERIFIED"        # no / wrong / unverified calendar, or bounds disagree: never approvable


class LimitKind(str, Enum):
    KILL_SWITCH = "KILL_SWITCH"
    DAILY_LOSS_LIMIT = "DAILY_LOSS_LIMIT"
    POSITION_LIMIT = "POSITION_LIMIT"
    EXPOSURE_LIMIT = "EXPOSURE_LIMIT"
    RESTRICTED_INSTRUMENT = "RESTRICTED_INSTRUMENT"
    MIN_EXPECTED_NET_R = "MIN_EXPECTED_NET_R"
    MAX_SPREAD = "MAX_SPREAD"
    TRADING_WINDOW = "TRADING_WINDOW"
    MAX_TRADES_PER_DAY = "MAX_TRADES_PER_DAY"


HARD_CONTROLS = frozenset({LimitKind.KILL_SWITCH, LimitKind.DAILY_LOSS_LIMIT, LimitKind.POSITION_LIMIT,
                           LimitKind.EXPOSURE_LIMIT, LimitKind.RESTRICTED_INSTRUMENT})
# Controls whose authoritative evidence MUST explicitly bind to prediction.instrument_id (missing/wrong fails closed).
# Portfolio/account/engine-wide controls (KILL_SWITCH, DAILY_LOSS_LIMIT, POSITION_LIMIT, EXPOSURE_LIMIT,
# MAX_TRADES_PER_DAY, TRADING_WINDOW) accept unscoped (None) evidence without fabricating synthetic account IDs;
# if an instrument_id is populated on them, it must still match prediction.instrument_id.
INSTRUMENT_SCOPED_LIMITS = frozenset({
    LimitKind.RESTRICTED_INSTRUMENT,
    LimitKind.MAX_SPREAD,
    LimitKind.MIN_EXPECTED_NET_R,
})
REJECTION_FOR_LIMIT: Dict[LimitKind, R] = {
    LimitKind.KILL_SWITCH: R.KILL_SWITCH_ACTIVE, LimitKind.DAILY_LOSS_LIMIT: R.DAILY_LOSS_LIMIT,
    LimitKind.POSITION_LIMIT: R.POSITION_LIMIT, LimitKind.EXPOSURE_LIMIT: R.EXPOSURE_LIMIT,
    LimitKind.RESTRICTED_INSTRUMENT: R.RESTRICTED_INSTRUMENT, LimitKind.MIN_EXPECTED_NET_R: R.MIN_EXPECTED_NET_R,
    LimitKind.MAX_SPREAD: R.MAX_SPREAD, LimitKind.TRADING_WINDOW: R.TRADING_WINDOW,
    LimitKind.MAX_TRADES_PER_DAY: R.MAX_TRADES_PER_DAY,
}

# Bounded freshness ceilings (seconds) reflecting natural market/risk observation cadences per control kind.
MAX_LIMIT_EVIDENCE_AGE_CEILINGS: Dict[LimitKind, int] = {
    LimitKind.KILL_SWITCH: 60,
    LimitKind.DAILY_LOSS_LIMIT: 120,
    LimitKind.POSITION_LIMIT: 60,
    LimitKind.EXPOSURE_LIMIT: 60,
    LimitKind.RESTRICTED_INSTRUMENT: 900,
    LimitKind.MIN_EXPECTED_NET_R: 60,
    LimitKind.MAX_SPREAD: 30,
    LimitKind.TRADING_WINDOW: 300,
    LimitKind.MAX_TRADES_PER_DAY: 120,
}

DEFAULT_LIMIT_EVIDENCE_MAX_AGES: Dict[LimitKind, int] = {
    LimitKind.KILL_SWITCH: 10,
    LimitKind.DAILY_LOSS_LIMIT: 30,
    LimitKind.POSITION_LIMIT: 30,
    LimitKind.EXPOSURE_LIMIT: 30,
    LimitKind.RESTRICTED_INSTRUMENT: 300,
    LimitKind.MIN_EXPECTED_NET_R: 30,
    LimitKind.MAX_SPREAD: 10,
    LimitKind.TRADING_WINDOW: 60,
    LimitKind.MAX_TRADES_PER_DAY: 30,
}

# Comparison semantics (documented in the contract §12.1). observed/limit are Decimals in the stated units.
_NUMERIC_RULES = {
    LimitKind.DAILY_LOSS_LIMIT: ("lt", False, True), LimitKind.POSITION_LIMIT: ("le", True, True),
    LimitKind.EXPOSURE_LIMIT: ("le", False, True), LimitKind.MIN_EXPECTED_NET_R: ("ge", False, False),
    LimitKind.MAX_SPREAD: ("le", False, True), LimitKind.MAX_TRADES_PER_DAY: ("le", True, True),
}
_FLAG_PASS = {LimitKind.KILL_SWITCH: False, LimitKind.RESTRICTED_INSTRUMENT: False, LimitKind.TRADING_WINDOW: True}


class CheckResult(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"


def _rfail(code: Enum, msg: str) -> RiskAssessmentContractError:
    return RiskAssessmentContractError(code, msg)


def derive_check_result(kind: LimitKind, observed_value: Optional[Decimal], limit_value: Optional[Decimal],
                        observed_flag: Optional[bool]) -> CheckResult:
    """The only result consistent with the evidence. Missing evidence is an error, never a PASS."""
    if kind in _FLAG_PASS:
        if observed_flag is None or observed_value is not None or limit_value is not None:
            raise _rfail(V.MISSING_LIMIT_EVIDENCE, f"{kind.value} needs observed_flag only (no numeric values)")
        return CheckResult.PASS if observed_flag is _FLAG_PASS[kind] else CheckResult.FAIL
    op, integral, non_negative = _NUMERIC_RULES[kind]
    if observed_value is None or limit_value is None or observed_flag is not None:
        raise _rfail(V.MISSING_LIMIT_EVIDENCE, f"{kind.value} needs observed_value and limit_value (no flag)")
    for name, v in (("observed_value", observed_value), ("limit_value", limit_value)):
        if non_negative and v < 0:
            raise _rfail(V.INCONSISTENT_LIMIT_EVIDENCE, f"{kind.value} {name} must be >= 0")
        if integral and v != v.to_integral_value():
            raise _rfail(V.INCONSISTENT_LIMIT_EVIDENCE, f"{kind.value} {name} must be a whole number")
    ok = {"lt": observed_value < limit_value, "le": observed_value <= limit_value,
          "ge": observed_value >= limit_value}[op]
    return CheckResult.PASS if ok else CheckResult.FAIL


@dataclass(frozen=True)
class LimitEvidenceRule(Record):
    """Per-limit-kind freshness ceiling and required evidence version inside RiskEvidencePolicy."""

    limit_kind: LimitKind
    expected_evidence_version: str
    max_age_seconds: int

    FIELDS = {
        "limit_kind": ENUM(LimitKind),
        "expected_evidence_version": STR,
        "max_age_seconds": INT,
    }

    def _validate(self) -> None:
        ceil = MAX_LIMIT_EVIDENCE_AGE_CEILINGS[self.limit_kind]
        if not 1 <= self.max_age_seconds <= ceil:
            raise _rfail(
                V.INVALID_RISK_ASSESSMENT,
                f"{self.limit_kind.value} max_age_seconds {self.max_age_seconds} must be in [1, {ceil}]",
            )


@dataclass(frozen=True)
class RiskEvidencePolicy(Record):
    """Versioned, bounded freshness & evidence-version policy bound into RiskAssessment content identity."""

    policy_id: str
    policy_version: str
    rules: Tuple[LimitEvidenceRule, ...]

    FIELDS = {
        "policy_id": STR,
        "policy_version": STR,
        "rules": TUP(REC(LimitEvidenceRule)),
    }

    def _validate(self) -> None:
        if self.policy_version != RISK_EVIDENCE_POLICY_VERSION:
            raise _rfail(V.INVALID_CONTRACT_VERSION, f"unsupported risk evidence policy_version {self.policy_version!r}")
        kinds = [r.limit_kind for r in self.rules]
        if len(set(kinds)) != len(kinds):
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "RiskEvidencePolicy rules must have unique limit_kind values")
        missing = sorted(k.value for k in HARD_CONTROLS - set(kinds))
        if missing:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, f"RiskEvidencePolicy must define rules for all hard controls; missing {missing}")

    def rule_for(self, kind: LimitKind) -> Optional[LimitEvidenceRule]:
        for r in self.rules:
            if r.limit_kind is kind:
                return r
        return None


def default_risk_evidence_policy(
    *,
    policy_id: str = "default_v1_evidence_policy",
    expected_evidence_version: str = DEFAULT_EVIDENCE_VERSION,
) -> RiskEvidencePolicy:
    rules = tuple(
        LimitEvidenceRule(kind, expected_evidence_version, DEFAULT_LIMIT_EVIDENCE_MAX_AGES[kind])
        for kind in LimitKind
    )
    return RiskEvidencePolicy(policy_id=policy_id, policy_version=RISK_EVIDENCE_POLICY_VERSION, rules=rules)


DEFAULT_RISK_EVIDENCE_POLICY = default_risk_evidence_policy()


@dataclass(frozen=True)
class TrustedRiskPolicy(Record):
    """Versioned, content-addressed trusted risk policy binding identity to its exact RiskEvidencePolicy."""

    policy_sha256: str
    risk_policy_id: str
    risk_policy_version: str
    evidence_policy: RiskEvidencePolicy

    FIELDS = {
        "policy_sha256": SHA,
        "risk_policy_id": STR,
        "risk_policy_version": STR,
        "evidence_policy": REC(RiskEvidencePolicy),
    }

    def _validate(self) -> None:
        if self.policy_sha256 != content_id(self, "policy_sha256"):
            raise _rfail(V.RISK_POLICY_MISMATCH, "policy_sha256 does not match trusted risk policy content")

    @classmethod
    def create(
        cls,
        *,
        risk_policy_id: str,
        risk_policy_version: str,
        evidence_policy: Optional[RiskEvidencePolicy] = None,
    ) -> "TrustedRiskPolicy":
        ep = _check(
            REC(RiskEvidencePolicy),
            evidence_policy or DEFAULT_RISK_EVIDENCE_POLICY,
            "TrustedRiskPolicy.evidence_policy",
        )
        draft = object.__new__(cls)
        for name, val in (
            ("policy_sha256", "0" * 64),
            ("risk_policy_id", risk_policy_id),
            ("risk_policy_version", risk_policy_version),
            ("evidence_policy", ep),
        ):
            object.__setattr__(draft, name, _check(cls.FIELDS[name], val, f"TrustedRiskPolicy.{name}"))
        return cls(
            policy_sha256=content_id(draft, "policy_sha256"),
            risk_policy_id=risk_policy_id,
            risk_policy_version=risk_policy_version,
            evidence_policy=ep,
        )


@runtime_checkable
class RiskPolicyResolver(Protocol):
    """Narrow read-only resolver for authoritative, content-addressed TrustedRiskPolicy definitions."""

    def resolve_risk_policy(
        self,
        risk_policy_id: str,
        risk_policy_version: str,
    ) -> Optional[TrustedRiskPolicy]: ...


class StaticRiskPolicyResolver:
    """In-memory authoritative store mapping (risk_policy_id, risk_policy_version) to TrustedRiskPolicy."""

    def __init__(self, policies: Iterable[TrustedRiskPolicy] = ()) -> None:
        self._policies: Dict[Tuple[str, str], TrustedRiskPolicy] = {}
        for pol in policies:
            self.add(pol)

    def add(self, pol: TrustedRiskPolicy) -> None:
        if not isinstance(pol, TrustedRiskPolicy):
            raise _rfail(V.INVALID_TYPE, "policies must be TrustedRiskPolicy instances")
        self._policies[(pol.risk_policy_id, pol.risk_policy_version)] = pol

    def resolve_risk_policy(
        self,
        risk_policy_id: str,
        risk_policy_version: str,
    ) -> Optional[TrustedRiskPolicy]:
        return self._policies.get((risk_policy_id, risk_policy_version))


@dataclass(frozen=True)
class RiskPolicyVerificationResult:
    """Result of resolving and content-verifying the risk policy & its RiskEvidencePolicy."""

    status: VerificationStatus
    policy_sha256: str
    resolved_policy: Optional[TrustedRiskPolicy] = None
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def _compute_policy_sha256(
    risk_policy_id: str,
    risk_policy_version: str,
    evidence_policy: RiskEvidencePolicy,
) -> str:
    return TrustedRiskPolicy.create(
        risk_policy_id=risk_policy_id,
        risk_policy_version=risk_policy_version,
        evidence_policy=evidence_policy,
    ).policy_sha256


def verify_risk_policy(
    *,
    risk_policy_id: str,
    risk_policy_version: str,
    evidence_policy: RiskEvidencePolicy,
    policy_resolver: Optional[Any] = None,
    expected_policy: Optional[TrustedRiskPolicy] = None,
) -> RiskPolicyVerificationResult:
    """Verify (risk_policy_id, risk_policy_version, evidence_policy) against an authoritative policy source."""
    claimed_sha = _compute_policy_sha256(risk_policy_id, risk_policy_version, evidence_policy)
    if policy_resolver is None and expected_policy is None:
        return RiskPolicyVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            policy_sha256=claimed_sha,
            resolved_policy=None,
            issues=("RISK_POLICY_RESOLVER_UNAVAILABLE",),
        )

    issues: List[str] = []
    candidates: List[TrustedRiskPolicy] = []

    if policy_resolver is not None:
        fn = getattr(policy_resolver, "resolve_risk_policy", None)
        if not callable(fn):
            issues.append("INVALID_RISK_POLICY_RESOLVER")
        else:
            try:
                res = fn(risk_policy_id, risk_policy_version)
            except Exception as exc:  # noqa: BLE001
                issues.append(f"RISK_POLICY_LOOKUP_ERROR:{exc}")
            else:
                if res is None:
                    issues.append(f"UNRESOLVED_RISK_POLICY:{risk_policy_id}@{risk_policy_version}")
                elif not isinstance(res, TrustedRiskPolicy):
                    issues.append("INVALID_RISK_POLICY_OBJECT")
                else:
                    candidates.append(res)

    if expected_policy is not None:
        if not isinstance(expected_policy, TrustedRiskPolicy):
            issues.append("INVALID_EXPECTED_POLICY_OBJECT")
        else:
            candidates.append(expected_policy)

    if issues or not candidates:
        return RiskPolicyVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            policy_sha256=claimed_sha,
            resolved_policy=None,
            issues=tuple(issues) if issues else ("RISK_POLICY_UNVERIFIED",),
        )

    verified_cand: Optional[TrustedRiskPolicy] = None
    for cand in candidates:
        try:
            for fname, fkind in TrustedRiskPolicy.FIELDS.items():
                _check(fkind, getattr(cand, fname), f"TrustedRiskPolicy.{fname}")
            if cand.policy_sha256 != content_id(cand, "policy_sha256"):
                issues.append("TAMPERED_TRUSTED_POLICY_SHA256")
                continue
        except Exception as exc:  # noqa: BLE001
            issues.append(f"CORRUPT_TRUSTED_POLICY:{exc}")
            continue
        if cand.risk_policy_id != risk_policy_id:
            issues.append(f"RISK_POLICY_ID_MISMATCH:{risk_policy_id}!={cand.risk_policy_id}")
        if cand.risk_policy_version != risk_policy_version:
            issues.append(f"RISK_POLICY_VERSION_MISMATCH:{risk_policy_version}!={cand.risk_policy_version}")
        if cand.evidence_policy != evidence_policy:
            issues.append("RISK_EVIDENCE_POLICY_MISMATCH")
        if cand.policy_sha256 != claimed_sha:
            issues.append("RISK_POLICY_SHA_MISMATCH")
        verified_cand = cand

    if len(candidates) == 2 and candidates[0] != candidates[1]:
        issues.append("EXPECTED_POLICY_DISAGREES_WITH_RESOLVER")

    if issues or verified_cand is None:
        return RiskPolicyVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            policy_sha256=claimed_sha,
            resolved_policy=None,
            issues=tuple(issues),
        )
    return RiskPolicyVerificationResult(
        status=VerificationStatus.VERIFIED,
        policy_sha256=verified_cand.policy_sha256,
        resolved_policy=verified_cand,
        issues=(),
    )


@dataclass(frozen=True)
class LimitCheck(Record):
    limit_id: str
    limit_kind: LimitKind
    limit_version: str
    result: CheckResult
    is_hard_control: bool
    observed_value: Optional[Decimal]
    limit_value: Optional[Decimal]
    observed_flag: Optional[bool]
    observed_at_utc: datetime
    evidence_source_id: str
    evidence_reference: str
    evidence_version: str
    max_evidence_age_seconds: int

    FIELDS = {
        "limit_id": STR, "limit_kind": ENUM(LimitKind), "limit_version": STR, "result": ENUM(CheckResult),
        "is_hard_control": BOOL, "observed_value": OPT(DEC), "limit_value": OPT(DEC), "observed_flag": OPT(BOOL),
        "observed_at_utc": DT, "evidence_source_id": STR, "evidence_reference": STR, "evidence_version": STR,
        "max_evidence_age_seconds": INT,
    }

    def _validate(self) -> None:
        # semantics come from limit_kind only; a custom limit_id can never change hardness, comparison, or evidence
        if self.is_hard_control != (self.limit_kind in HARD_CONTROLS):
            raise _rfail(V.INVALID_RISK_ASSESSMENT, f"{self.limit_kind.value} is_hard_control must be {self.limit_kind in HARD_CONTROLS}")
        ceil = MAX_LIMIT_EVIDENCE_AGE_CEILINGS[self.limit_kind]
        if not 1 <= self.max_evidence_age_seconds <= ceil:
            raise _rfail(
                V.INCONSISTENT_LIMIT_EVIDENCE,
                f"{self.limit_id}: max_evidence_age_seconds {self.max_evidence_age_seconds} must be in [1, {ceil}]",
            )
        want = derive_check_result(self.limit_kind, self.observed_value, self.limit_value, self.observed_flag)
        if self.result is not want:
            raise _rfail(V.INCONSISTENT_LIMIT_EVIDENCE,
                         f"{self.limit_id}: result {self.result.value} contradicts its evidence (derived {want.value})")

    @classmethod
    def evaluate(
        cls,
        limit_id: str,
        kind: LimitKind,
        limit_version: str,
        *,
        observed_value: Optional[Decimal] = None,
        limit_value: Optional[Decimal] = None,
        observed_flag: Optional[bool] = None,
        observed_at_utc: Any = None,
        evidence_source_id: Any = None,
        evidence_reference: Any = None,
        evidence_version: Any = None,
        max_evidence_age_seconds: Any = None,
    ) -> "LimitCheck":
        k = _check(ENUM(LimitKind), kind, "LimitCheck.limit_kind")
        ov = _check(OPT(DEC), observed_value, "LimitCheck.observed_value")
        lv = _check(OPT(DEC), limit_value, "LimitCheck.limit_value")
        fl = _check(OPT(BOOL), observed_flag, "LimitCheck.observed_flag")
        for req_name, req_kind, req_val in (
            ("observed_at_utc", DT, observed_at_utc),
            ("evidence_source_id", STR, evidence_source_id),
            ("evidence_reference", STR, evidence_reference),
            ("evidence_version", STR, evidence_version),
            ("max_evidence_age_seconds", INT, max_evidence_age_seconds),
        ):
            if req_val is None:
                raise _rfail(V.MISSING_LIMIT_EVIDENCE, f"{limit_id}: {req_name} is required (missing evidence fails closed)")
            _check(req_kind, req_val, f"LimitCheck.{req_name}")
        return cls(
            limit_id, k, limit_version, derive_check_result(k, ov, lv, fl), k in HARD_CONTROLS, ov, lv, fl,
            observed_at_utc, evidence_source_id, evidence_reference, evidence_version, max_evidence_age_seconds,
        )


@dataclass(frozen=True)
class ResolvedLimitEvidence(Record):
    """Authoritative, content-addressed risk-control observation resolved from an external source."""

    evidence_digest: str
    evidence_source_id: str
    evidence_reference: str
    evidence_version: str
    limit_kind: LimitKind
    instrument_id: Optional[str]
    observed_value: Optional[Decimal]
    limit_value: Optional[Decimal]
    observed_flag: Optional[bool]
    observed_at_utc: datetime

    FIELDS = {
        "evidence_digest": SHA,
        "evidence_source_id": STR,
        "evidence_reference": STR,
        "evidence_version": STR,
        "limit_kind": ENUM(LimitKind),
        "instrument_id": OPT(STR),
        "observed_value": OPT(DEC),
        "limit_value": OPT(DEC),
        "observed_flag": OPT(BOOL),
        "observed_at_utc": DT,
    }

    def _validate(self) -> None:
        derive_check_result(self.limit_kind, self.observed_value, self.limit_value, self.observed_flag)
        if self.evidence_digest != content_id(self, "evidence_digest"):
            raise _rfail(V.LIMIT_EVIDENCE_VERIFICATION_FAILED, "evidence_digest does not match evidence record content")

    @classmethod
    def create(
        cls,
        *,
        evidence_source_id: str,
        evidence_reference: str,
        evidence_version: str,
        limit_kind: LimitKind,
        observed_at_utc: datetime,
        observed_value: Optional[Decimal] = None,
        limit_value: Optional[Decimal] = None,
        observed_flag: Optional[bool] = None,
        instrument_id: Optional[str] = None,
    ) -> "ResolvedLimitEvidence":
        draft = object.__new__(cls)
        for name, val in (
            ("evidence_digest", "0" * 64),
            ("evidence_source_id", evidence_source_id),
            ("evidence_reference", evidence_reference),
            ("evidence_version", evidence_version),
            ("limit_kind", limit_kind),
            ("instrument_id", instrument_id),
            ("observed_value", observed_value),
            ("limit_value", limit_value),
            ("observed_flag", observed_flag),
            ("observed_at_utc", observed_at_utc),
        ):
            object.__setattr__(draft, name, _check(cls.FIELDS[name], val, f"ResolvedLimitEvidence.{name}"))
        return cls(
            evidence_digest=content_id(draft, "evidence_digest"),
            evidence_source_id=evidence_source_id,
            evidence_reference=evidence_reference,
            evidence_version=evidence_version,
            limit_kind=limit_kind,
            instrument_id=instrument_id,
            observed_value=observed_value,
            limit_value=limit_value,
            observed_flag=observed_flag,
            observed_at_utc=observed_at_utc,
        )

    @classmethod
    def from_limit_check(
        cls,
        check: LimitCheck,
        *,
        instrument_id: Optional[str] = None,
    ) -> "ResolvedLimitEvidence":
        return cls.create(
            evidence_source_id=check.evidence_source_id,
            evidence_reference=check.evidence_reference,
            evidence_version=check.evidence_version,
            limit_kind=check.limit_kind,
            observed_at_utc=check.observed_at_utc,
            observed_value=check.observed_value,
            limit_value=check.limit_value,
            observed_flag=check.observed_flag,
            instrument_id=instrument_id,
        )


@runtime_checkable
class RiskEvidenceResolver(Protocol):
    """Narrow read-only resolver for authoritative risk-control observation records."""

    def resolve_limit_evidence(
        self,
        evidence_source_id: str,
        evidence_reference: str,
        evidence_version: str,
        *,
        limit_kind: LimitKind,
    ) -> Optional[ResolvedLimitEvidence]: ...


class StaticRiskEvidenceResolver:
    """In-memory authoritative store mapping (source, reference, version, limit_kind[, instrument_id]) to evidence."""

    def __init__(self, records: Iterable[ResolvedLimitEvidence] = ()) -> None:
        self._records: Dict[Tuple[str, str, str, LimitKind], ResolvedLimitEvidence] = {}
        self._by_inst: Dict[Tuple[str, str, str, LimitKind, str], ResolvedLimitEvidence] = {}
        for rec in records:
            self.add(rec)

    def add(self, rec: ResolvedLimitEvidence) -> None:
        if not isinstance(rec, ResolvedLimitEvidence):
            raise _rfail(V.INVALID_TYPE, "records must be ResolvedLimitEvidence instances")
        key = (rec.evidence_source_id, rec.evidence_reference, rec.evidence_version, rec.limit_kind)
        self._records[key] = rec
        if rec.instrument_id is not None:
            self._by_inst[(*key, rec.instrument_id)] = rec

    def add_from_checks(
        self,
        checks: Iterable[LimitCheck],
        *,
        instrument_id: Optional[str] = None,
        scope_all: bool = False,
    ) -> None:
        for c in checks:
            use_iid = instrument_id if (scope_all or c.limit_kind in INSTRUMENT_SCOPED_LIMITS) else None
            self.add(ResolvedLimitEvidence.from_limit_check(c, instrument_id=use_iid))

    def resolve_limit_evidence(
        self,
        evidence_source_id: str,
        evidence_reference: str,
        evidence_version: str,
        *,
        limit_kind: LimitKind,
        instrument_id: Optional[str] = None,
    ) -> Optional[ResolvedLimitEvidence]:
        key = (evidence_source_id, evidence_reference, evidence_version, limit_kind)
        if instrument_id is not None and (*key, instrument_id) in self._by_inst:
            return self._by_inst[(*key, instrument_id)]
        return self._records.get(key)


@dataclass(frozen=True)
class RiskEvidenceVerificationResult:
    """Result of resolving and cross-checking every LimitCheck against authoritative evidence records."""

    status: VerificationStatus
    verified_limit_ids: Tuple[str, ...]
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def _unverified_evidence(*issues: str) -> RiskEvidenceVerificationResult:
    return RiskEvidenceVerificationResult(
        status=VerificationStatus.UNVERIFIED,
        verified_limit_ids=(),
        issues=tuple(issues),
    )


def verify_risk_evidence(
    prediction: Prediction,
    limit_checks: Sequence[LimitCheck],
    *,
    assessed_at_utc: datetime,
    evidence_policy: RiskEvidencePolicy,
    evidence_resolver: Optional[Any],
) -> RiskEvidenceVerificationResult:
    """Resolve every LimitCheck against an authoritative RiskEvidenceResolver and check freshness/integrity."""
    if evidence_resolver is None:
        return _unverified_evidence("RISK_EVIDENCE_RESOLVER_UNAVAILABLE")
    resolve_fn = getattr(evidence_resolver, "resolve_limit_evidence", None)
    if not callable(resolve_fn):
        return _unverified_evidence("INVALID_RISK_EVIDENCE_RESOLVER")

    issues: List[str] = []
    verified_ids: List[str] = []
    checks = tuple(limit_checks)
    missing = sorted(k.value for k in HARD_CONTROLS - {c.limit_kind for c in checks})
    if missing:
        issues.append(f"MISSING_HARD_CONTROLS:{','.join(missing)}")

    for c in checks:
        rule = evidence_policy.rule_for(c.limit_kind)
        if rule is None:
            issues.append(f"MISSING_POLICY_RULE:{c.limit_kind.value}")
            continue
        try:
            try:
                ev = resolve_fn(
                    c.evidence_source_id,
                    c.evidence_reference,
                    c.evidence_version,
                    limit_kind=c.limit_kind,
                    instrument_id=prediction.instrument_id,
                )
            except TypeError:
                ev = resolve_fn(
                    c.evidence_source_id,
                    c.evidence_reference,
                    c.evidence_version,
                    limit_kind=c.limit_kind,
                )
        except Exception as exc:  # noqa: BLE001
            issues.append(f"EVIDENCE_RESOLVER_ERROR:{c.limit_id}:{exc}")
            continue
        if ev is None:
            issues.append(f"UNRESOLVED_EVIDENCE:{c.limit_id}")
            continue
        if not isinstance(ev, ResolvedLimitEvidence):
            issues.append(f"INVALID_EVIDENCE_RECORD_TYPE:{c.limit_id}")
            continue
        try:
            for fname, fkind in ResolvedLimitEvidence.FIELDS.items():
                _check(fkind, getattr(ev, fname), f"ResolvedLimitEvidence.{fname}")
            derive_check_result(ev.limit_kind, ev.observed_value, ev.limit_value, ev.observed_flag)
            if ev.evidence_digest != content_id(ev, "evidence_digest"):
                issues.append(f"TAMPERED_EVIDENCE_DIGEST:{c.limit_id}")
                continue
        except Exception as exc:  # noqa: BLE001
            issues.append(f"CORRUPT_EVIDENCE_RECORD:{c.limit_id}:{exc}")
            continue

        c_issues: List[str] = []
        if ev.evidence_source_id != c.evidence_source_id:
            c_issues.append(f"EVIDENCE_SOURCE_MISMATCH:{c.limit_id}")
        if ev.evidence_reference != c.evidence_reference:
            c_issues.append(f"EVIDENCE_REFERENCE_MISMATCH:{c.limit_id}")
        if ev.evidence_version != c.evidence_version:
            c_issues.append(f"EVIDENCE_VERSION_MISMATCH:{c.limit_id}")
        if ev.limit_kind is not c.limit_kind:
            c_issues.append(f"EVIDENCE_LIMIT_KIND_MISMATCH:{c.limit_id}")
        if ev.observed_at_utc != c.observed_at_utc:
            c_issues.append(f"EVIDENCE_OBSERVED_AT_MISMATCH:{c.limit_id}")
        if ev.observed_value != c.observed_value:
            c_issues.append(f"EVIDENCE_OBSERVED_VALUE_MISMATCH:{c.limit_id}")
        if ev.limit_value != c.limit_value:
            c_issues.append(f"EVIDENCE_LIMIT_VALUE_MISMATCH:{c.limit_id}")
        if ev.observed_flag != c.observed_flag:
            c_issues.append(f"EVIDENCE_OBSERVED_FLAG_MISMATCH:{c.limit_id}")
        if c.limit_kind in INSTRUMENT_SCOPED_LIMITS:
            if not ev.instrument_id:
                c_issues.append(f"MISSING_EVIDENCE_INSTRUMENT_ID:{c.limit_id}")
            elif ev.instrument_id != prediction.instrument_id:
                c_issues.append(f"EVIDENCE_INSTRUMENT_MISMATCH:{c.limit_id}")
        elif ev.instrument_id is not None and ev.instrument_id != prediction.instrument_id:
            c_issues.append(f"EVIDENCE_INSTRUMENT_MISMATCH:{c.limit_id}")
        if ev.evidence_version != rule.expected_evidence_version:
            c_issues.append(f"EVIDENCE_POLICY_VERSION_MISMATCH:{c.limit_id}")
        if ev.observed_at_utc > assessed_at_utc:
            c_issues.append(f"EVIDENCE_FUTURE_DATED:{c.limit_id}")
        allowed_age = min(c.max_evidence_age_seconds, rule.max_age_seconds)
        if (assessed_at_utc - ev.observed_at_utc).total_seconds() > allowed_age:
            c_issues.append(f"EVIDENCE_STALE:{c.limit_id}")

        if c_issues:
            issues.extend(c_issues)
        else:
            verified_ids.append(c.limit_id)

    if issues:
        return _unverified_evidence(*issues)
    return RiskEvidenceVerificationResult(
        status=VerificationStatus.VERIFIED,
        verified_limit_ids=tuple(verified_ids),
        issues=(),
    )


@dataclass(frozen=True)
class RiskOverride(Record):
    """An explicit, auditable, scoped and time-limited exception for SOFT limits only."""

    override_id: str
    authorized_by: str
    authorization_reference: str
    justification: str
    instrument_id: str
    overridden_limit_ids: Tuple[str, ...]
    granted_at_utc: datetime
    expires_at_utc: datetime

    FIELDS = {"override_id": STR, "authorized_by": STR, "authorization_reference": STR, "justification": STR,
              "instrument_id": STR, "overridden_limit_ids": TUP(STR), "granted_at_utc": DT, "expires_at_utc": DT}

    def _validate(self) -> None:
        ids = self.overridden_limit_ids
        if not ids or len(set(ids)) != len(ids):
            raise _rfail(V.INVALID_OVERRIDE, "an override names one or more distinct limit_ids (no blanket overrides)")
        if any(x.strip() in ("*", "ALL") for x in ids):
            raise _rfail(V.INVALID_OVERRIDE, "wildcard overrides are not allowed")
        if not self.granted_at_utc < self.expires_at_utc:
            raise _rfail(V.INVALID_OVERRIDE, "override expires_at must be after granted_at")
        if self.expires_at_utc - self.granted_at_utc > MAX_OVERRIDE_DURATION:
            raise _rfail(V.INVALID_OVERRIDE, f"overrides are limited to {MAX_OVERRIDE_DURATION}")


@dataclass(frozen=True)
class RiskAssessment(Record):
    contract_version: str
    risk_assessment_id: str
    prediction_id: str
    instrument_id: str
    prediction_direction: Direction
    prediction_usage_class: UsageClass
    prediction_expected_net_r_status: NetRStatus
    prediction_probabilities_calibrated: bool
    prediction_expires_at_utc: datetime
    prediction_state_id: str
    prediction_state: PredictionState
    prediction_state_evaluated_at_utc: datetime
    max_state_age_seconds: int
    instrument_verification: VerificationStatus
    snapshot_verification: VerificationStatus
    label_verification: VerificationStatus
    evidence_verification: VerificationStatus
    policy_verification: VerificationStatus
    artifact_verification: VerificationStatus
    session_verification: SessionVerification
    evidence_policy: RiskEvidencePolicy
    risk_policy_id: str
    risk_policy_version: str
    risk_policy_sha256: str
    assessed_at_utc: datetime
    status: RiskStatus
    rejection_reasons: Tuple[R, ...]
    limit_checks: Tuple[LimitCheck, ...]
    overrides: Tuple[RiskOverride, ...]
    notes: Optional[str]

    FIELDS = {
        "contract_version": STR, "risk_assessment_id": SHA, "prediction_id": SHA, "instrument_id": STR,
        "prediction_direction": ENUM(Direction), "prediction_usage_class": ENUM(UsageClass),
        "prediction_expected_net_r_status": ENUM(NetRStatus), "prediction_probabilities_calibrated": BOOL,
        "prediction_expires_at_utc": DT, "prediction_state_id": SHA, "prediction_state": ENUM(PredictionState),
        "prediction_state_evaluated_at_utc": DT, "max_state_age_seconds": INT,
        "instrument_verification": ENUM(VerificationStatus), "snapshot_verification": ENUM(VerificationStatus),
        "label_verification": ENUM(VerificationStatus), "evidence_verification": ENUM(VerificationStatus),
        "policy_verification": ENUM(VerificationStatus),
        "artifact_verification": ENUM(VerificationStatus),
        "session_verification": ENUM(SessionVerification), "evidence_policy": REC(RiskEvidencePolicy),
        "risk_policy_id": STR, "risk_policy_version": STR, "risk_policy_sha256": SHA,
        "assessed_at_utc": DT, "status": ENUM(RiskStatus), "rejection_reasons": TUP(ENUM(R)),
        "limit_checks": TUP(REC(LimitCheck)), "overrides": TUP(REC(RiskOverride)), "notes": OPT(STR),
    }

    def _validate(self) -> None:
        if self.contract_version != RISK_ASSESSMENT_CONTRACT_VERSION:
            raise _rfail(V.INVALID_CONTRACT_VERSION, f"unsupported risk assessment contract_version {self.contract_version!r}")
        if self.prediction_state_evaluated_at_utc > self.assessed_at_utc:
            raise _rfail(V.TIMESTAMP_ORDER, "the prediction state must be evaluated at or before the assessment")
        if not 1 <= self.max_state_age_seconds <= MAX_STATE_AGE_LIMIT_SECONDS:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, f"max_state_age_seconds must be in [1, {MAX_STATE_AGE_LIMIT_SECONDS}]")
        if self.prediction_state is PredictionState.VALID and self.prediction_state_evaluated_at_utc >= self.prediction_expires_at_utc:
            raise _rfail(V.STATE_MISMATCH, "a state evaluated at or after the prediction's expiry cannot be VALID")
        if len(set(self.rejection_reasons)) != len(self.rejection_reasons):
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "rejection_reasons must be unique")
        ids = [c.limit_id for c in self.limit_checks]
        if len(set(ids)) != len(ids):
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "limit_checks must have unique limit_ids")
        for c in self.limit_checks:
            rule = self.evidence_policy.rule_for(c.limit_kind)
            if rule is None:
                raise _rfail(V.INVALID_RISK_ASSESSMENT, f"evidence_policy lacks rule for {c.limit_kind.value}")
            if c.evidence_version != rule.expected_evidence_version:
                raise _rfail(
                    V.EVIDENCE_VERSION_MISMATCH,
                    f"{c.limit_id}: evidence_version {c.evidence_version!r} != policy {rule.expected_evidence_version!r}",
                )
            if c.observed_at_utc > self.assessed_at_utc:
                raise _rfail(
                    V.FUTURE_LIMIT_EVIDENCE,
                    f"{c.limit_id}: observed_at_utc {c.observed_at_utc.isoformat()} is after assessed_at_utc",
                )
        checks = {c.limit_id: c for c in self.limit_checks}
        for o in self.overrides:
            if o.instrument_id != self.instrument_id:
                raise _rfail(V.INVALID_OVERRIDE, "an override is scoped to the assessed instrument only")
            for lid in o.overridden_limit_ids:
                if lid not in checks:
                    raise _rfail(V.INVALID_OVERRIDE, f"override names unknown limit_id {lid!r}")
                if checks[lid].is_hard_control:
                    raise _rfail(V.HARD_CONTROL_OVERRIDE, f"{lid} is a hard control ({checks[lid].limit_kind.value}) and can never be overridden")
        st = self.status
        if self.prediction_direction is Direction.NO_TRADE:
            if st is not RiskStatus.NOT_APPLICABLE:
                raise _rfail(V.INVALID_RISK_ASSESSMENT, "a NO_TRADE prediction is NOT_APPLICABLE: it can never be approved or made executable")
            if self.rejection_reasons or self.overrides:
                raise _rfail(V.INVALID_RISK_ASSESSMENT, "NOT_APPLICABLE carries no rejection reasons or overrides")
        elif st is RiskStatus.NOT_APPLICABLE:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "NOT_APPLICABLE is only for NO_TRADE predictions")
        if st is RiskStatus.REJECTED and not self.rejection_reasons:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "REJECTED needs at least one machine-readable rejection reason")
        expected_policy_sha = _compute_policy_sha256(self.risk_policy_id, self.risk_policy_version, self.evidence_policy)
        if self.risk_policy_sha256 != expected_policy_sha:
            raise _rfail(V.RISK_POLICY_MISMATCH, "risk_policy_sha256 does not match risk_policy_id/version/evidence_policy")
        if st is RiskStatus.APPROVED:
            self._validate_approval(checks)
        if self.risk_assessment_id != content_id(self, "risk_assessment_id"):
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "risk_assessment_id must be the SHA-256 of the assessment content")

    def _validate_approval(self, checks: Dict[str, LimitCheck]) -> None:
        if self.rejection_reasons:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "APPROVED carries no rejection reasons")
        if self.prediction_usage_class is not UsageClass.LIVE_FAITHFUL:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "research/retrospective predictions can never be approved")
        if self.prediction_state is not PredictionState.VALID:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "only a VALID prediction can be approved")
        if self.assessed_at_utc >= self.prediction_expires_at_utc:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "a prediction cannot be approved at or after its expiry")
        if (self.assessed_at_utc - self.prediction_state_evaluated_at_utc).total_seconds() > self.max_state_age_seconds:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "the prediction state is older than max_state_age_seconds")
        if self.instrument_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.INSTRUMENT_VERIFICATION_FAILED, "instrument specification was not verified against Step 1 registry")
        if self.snapshot_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.SNAPSHOT_PROVENANCE_FAILED, "input data/chart snapshots were not verified against Step 2 manifests")
        if self.label_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.LABEL_DEFINITION_MISMATCH, "label definition was not verified against an authoritative resolver")
        if self.evidence_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.LIMIT_EVIDENCE_VERIFICATION_FAILED, "limit-check evidence was not verified against an authoritative resolver")
        if self.policy_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.RISK_POLICY_MISMATCH, "risk policy was not verified against an authoritative trusted policy")
        if self.artifact_verification is not VerificationStatus.VERIFIED:
            raise _rfail(V.ARTIFACT_PROVENANCE_FAILED, "ML model/feature/policy/calibration/cost artifacts were not verified")
        if self.session_verification is SessionVerification.UNVERIFIED:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "the trading session was not verified against the exchange calendar")
        if self.prediction_expected_net_r_status is not NetRStatus.AVAILABLE or not self.prediction_probabilities_calibrated:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, "approval needs calibrated probabilities and an AVAILABLE expected net R")
        kinds = {c.limit_kind for c in checks.values()}
        missing = sorted(k.value for k in HARD_CONTROLS - kinds)
        if missing:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, f"approval requires every hard control to be evaluated; missing {missing}")
        for c in checks.values():
            rule = self.evidence_policy.rule_for(c.limit_kind)
            assert rule is not None
            allowed_age = min(c.max_evidence_age_seconds, rule.max_age_seconds)
            age_s = (self.assessed_at_utc - c.observed_at_utc).total_seconds()
            if age_s > allowed_age:
                raise _rfail(
                    V.STALE_LIMIT_EVIDENCE,
                    f"{c.limit_id} ({c.limit_kind.value}): evidence age {age_s}s exceeds allowed {allowed_age}s",
                )
            if c.result is CheckResult.FAIL:
                if c.is_hard_control:
                    raise _rfail(V.HARD_CONTROL_OVERRIDE, f"hard control {c.limit_id} failed; approval is impossible")
                if not any(c.limit_id in o.overridden_limit_ids and o.granted_at_utc <= self.assessed_at_utc < o.expires_at_utc
                           for o in self.overrides):
                    raise _rfail(V.INVALID_RISK_ASSESSMENT, f"soft limit {c.limit_id} failed without an in-force override")

    @property
    def is_approved(self) -> bool:
        """Stored status indicator ONLY; never execution authorization. Use is_execution_eligible()."""
        return self.status is RiskStatus.APPROVED


def _probabilities_calibrated(p: Prediction) -> bool:
    kinds = [p.direction_probabilities.kind]
    if p.outcome_probabilities is not None:
        kinds.append(p.outcome_probabilities.kind)
    return all(k is ProbabilityKind.CALIBRATED for k in kinds)


def _verify_us_futures_session(prediction: Prediction, calendar: Any) -> SessionVerification:
    """Verify US index futures horizon against actual Step 1 USFuturesCalendarAdapter / CMEGlobexCalendar.

    Uses only Step 1's trade_date_for, is_trading_day(..., require_verified=True), and
    classify_session(..., require_verified=True). Never hardcodes CME hours or bypasses maintenance breaks.
    """
    h = prediction.horizon
    trade_fn = getattr(calendar, "trade_date_for", None)
    trading_day_fn = getattr(calendar, "is_trading_day", None)
    classify_fn = getattr(calendar, "classify_session", None)
    if not callable(trade_fn) or not callable(trading_day_fn) or not callable(classify_fn):
        return SessionVerification.UNVERIFIED
    try:
        assert h.session_open_utc is not None and h.session_close_utc is not None
        td = trade_fn(h.start_utc)
        if not isinstance(td, date):
            return SessionVerification.UNVERIFIED
        if trade_fn(h.session_open_utc) != td:
            return SessionVerification.UNVERIFIED
        if trade_fn(h.expected_end_utc - timedelta(microseconds=1)) != td:
            return SessionVerification.UNVERIFIED
        if trade_fn(h.session_close_utc - timedelta(microseconds=1)) != td:
            return SessionVerification.UNVERIFIED
        if not trading_day_fn(td, require_verified=True):
            return SessionVerification.UNVERIFIED
        if h.session_id != f"{canonical_calendar(h.calendar_id)}_{td.isoformat()}":
            return SessionVerification.UNVERIFIED

        # Session open/close must align with real Step 1 session boundaries (not closed/maintenance, not mid-session)
        prev_inst = h.session_open_utc - timedelta(microseconds=1)
        prev_cls = classify_fn(prev_inst, require_verified=True)
        if prev_cls not in ("CLOSED", "MAINTENANCE_BREAK") and trade_fn(prev_inst) == td:
            return SessionVerification.UNVERIFIED
        open_cls = classify_fn(h.session_open_utc, require_verified=True)
        if open_cls not in ("ETH", "RTH"):
            return SessionVerification.UNVERIFIED
        close_cls = classify_fn(h.session_close_utc, require_verified=True)
        if close_cls not in ("CLOSED", "MAINTENANCE_BREAK"):
            return SessionVerification.UNVERIFIED

        # Every minute in the declared session + exact start/end instants must be open & on the same Globex trade date
        step = timedelta(minutes=1)
        cur = h.session_open_utc
        while cur < h.session_close_utc:
            if classify_fn(cur, require_verified=True) not in ("ETH", "RTH") or trade_fn(cur) != td:
                return SessionVerification.UNVERIFIED
            cur += step
        for edge in (h.start_utc, h.expected_end_utc - timedelta(microseconds=1), h.session_close_utc - timedelta(microseconds=1)):
            if classify_fn(edge, require_verified=True) not in ("ETH", "RTH") or trade_fn(edge) != td:
                return SessionVerification.UNVERIFIED
    except Exception:  # noqa: BLE001 - FuturesInputError (unverified year) or calendar error fails closed
        return SessionVerification.UNVERIFIED
    return SessionVerification.VERIFIED


def verify_session_with_calendar(
    prediction: Prediction,
    calendar: Any,
    *,
    instrument_verification: Optional[InstrumentVerificationResult] = None,
    registry: Any = None,
) -> SessionVerification:
    """Compare horizon session against Step 1 calendar's VERIFIED session rules. Fails closed to UNVERIFIED."""
    h = prediction.horizon
    cal_id = canonical_calendar(h.calendar_id)

    if registry is not None and instrument_verification is None:
        instrument_verification = verify_instrument_specification(prediction, registry)
    if instrument_verification is not None:
        if not instrument_verification.is_verified:
            return SessionVerification.UNVERIFIED
        if instrument_verification.verified_calendar_id is not None and instrument_verification.verified_calendar_id != cal_id:
            return SessionVerification.UNVERIFIED

    if h.session_kind is SessionKind.CONTINUOUS:
        if calendar is not None:
            md = getattr(calendar, "metadata", None)
            if md is None or canonical_calendar(md.calendar_id) != cal_id or md.calendar_version != h.calendar_version:
                return SessionVerification.UNVERIFIED
        return SessionVerification.NOT_REQUIRED

    if calendar is None:
        return SessionVerification.UNVERIFIED
    md = getattr(calendar, "metadata", None)
    if md is None or canonical_calendar(md.calendar_id) != cal_id or md.calendar_version != h.calendar_version:
        return SessionVerification.UNVERIFIED

    if cal_id == "XCME_GLOBEX":
        return _verify_us_futures_session(prediction, calendar)

    bounds_fn = getattr(getattr(calendar, "inner", None), "session_bounds", None)
    classify_fn = getattr(calendar, "classify_session", None)
    if bounds_fn is None or not callable(classify_fn):
        return SessionVerification.UNVERIFIED

    try:
        assert h.session_open_utc is not None and h.session_close_utc is not None
        day = calendar.trade_date_for(h.session_open_utc)
        if cal_id in ("XNYS", "XNAS"):
            cal_late = getattr(calendar, "options_late_close", None)
            if prediction.segment == "US_EQUITY":
                if cal_late is True:
                    return SessionVerification.UNVERIFIED
                late_close = False
            else:
                inst_late = instrument_verification.options_late_close if instrument_verification is not None else None
                if inst_late is not None and cal_late is not None and bool(cal_late) != inst_late:
                    return SessionVerification.UNVERIFIED
                late_close = inst_late if inst_late is not None else bool(cal_late)
            bounds = bounds_fn(day, options_late_close=late_close, require_verified=True)
            if bounds is None or (bounds[0].astimezone(UTC), bounds[1].astimezone(UTC)) != (h.session_open_utc, h.session_close_utc):
                return SessionVerification.UNVERIFIED
            # Confirm Step 1 classify_session agrees across the horizon interval when adapter matches late-close mode
            if cal_late is None or bool(cal_late) == late_close:
                if classify_fn(h.start_utc, require_verified=True) != "REGULAR":
                    return SessionVerification.UNVERIFIED
                if classify_fn(h.expected_end_utc - timedelta(microseconds=1), require_verified=True) != "REGULAR":
                    return SessionVerification.UNVERIFIED
        else:
            bounds = bounds_fn(day, require_verified=True)
            if bounds is None or (bounds[0].astimezone(UTC), bounds[1].astimezone(UTC)) != (h.session_open_utc, h.session_close_utc):
                return SessionVerification.UNVERIFIED
            if classify_fn(h.start_utc, require_verified=True) == "CLOSED":
                return SessionVerification.UNVERIFIED
            if classify_fn(h.expected_end_utc - timedelta(microseconds=1), require_verified=True) == "CLOSED":
                return SessionVerification.UNVERIFIED
    except Exception:  # noqa: BLE001 - unverified year / calendar error: cannot be proven
        return SessionVerification.UNVERIFIED

    if h.session_id != f"{cal_id}_{day.isoformat()}":
        return SessionVerification.UNVERIFIED
    return SessionVerification.VERIFIED


def assess_prediction(
    prediction: Prediction,
    state: PredictionStateRecord,
    *,
    risk_policy_id: str,
    risk_policy_version: str,
    assessed_at_utc: datetime,
    limit_checks: Sequence[LimitCheck],
    overrides: Sequence[RiskOverride] = (),
    calendar: Any = None,
    registry: Any = None,
    snapshot_resolver: Any = None,
    label_resolver: Any = None,
    evidence_resolver: Any = None,
    policy_resolver: Any = None,
    artifact_resolver: Any = None,
    expected_policy: Optional[TrustedRiskPolicy] = None,
    evidence_policy: Optional[RiskEvidencePolicy] = None,
    max_state_age_seconds: int = DEFAULT_MAX_STATE_AGE_SECONDS,
    policy_rejections: Iterable[R] = (),
    notes: Optional[str] = None,
) -> RiskAssessment:
    """Derive the contract-correct status/reasons from externally resolved limit checks and authoritative provenance."""
    if not isinstance(prediction, Prediction) or not isinstance(state, PredictionStateRecord):
        raise _rfail(V.INVALID_TYPE, "assess_prediction needs a Prediction and its PredictionStateRecord")
    try:
        verify_prediction_state(state, prediction)       # never trust a hand-made state record
    except PredictionContractError as exc:
        raise _rfail(V.STATE_MISMATCH, str(exc)) from None
    at = _check(DT, assessed_at_utc, "assessed_at_utc")
    # Resolve effective evidence_policy: if caller omitted evidence_policy, bind from resolved/expected trusted policy
    # (when available); if caller supplied evidence_policy explicitly, verify it exact-matches the trusted policy.
    if evidence_policy is not None:
        policy = _check(REC(RiskEvidencePolicy), evidence_policy, "evidence_policy")
    else:
        resolved_ep: Optional[RiskEvidencePolicy] = None
        if expected_policy is not None and isinstance(expected_policy, TrustedRiskPolicy):
            if expected_policy.risk_policy_id == risk_policy_id and expected_policy.risk_policy_version == risk_policy_version:
                resolved_ep = expected_policy.evidence_policy
        if resolved_ep is None and policy_resolver is not None:
            fn = getattr(policy_resolver, "resolve_risk_policy", None)
            if callable(fn):
                try:
                    cand = fn(risk_policy_id, risk_policy_version)
                except Exception:  # noqa: BLE001
                    cand = None
                if isinstance(cand, TrustedRiskPolicy):
                    resolved_ep = cand.evidence_policy
        policy = _check(REC(RiskEvidencePolicy), resolved_ep or DEFAULT_RISK_EVIDENCE_POLICY, "evidence_policy")

    policy_ver = verify_risk_policy(
        risk_policy_id=risk_policy_id,
        risk_policy_version=risk_policy_version,
        evidence_policy=policy,
        policy_resolver=policy_resolver,
        expected_policy=expected_policy,
    )
    checks = tuple(limit_checks)
    ovs = tuple(overrides)

    stale_evidence = False
    for c in checks:
        if c.limit_kind is LimitKind.MIN_EXPECTED_NET_R and c.observed_value != prediction.expected_net_r.expected_net_r:
            raise _rfail(V.PREDICTION_MISMATCH, "MIN_EXPECTED_NET_R observed_value must equal the prediction's expected_net_r")
        rule = policy.rule_for(c.limit_kind)
        if rule is None:
            raise _rfail(V.INVALID_RISK_ASSESSMENT, f"evidence_policy lacks rule for {c.limit_kind.value}")
        if c.evidence_version != rule.expected_evidence_version:
            raise _rfail(
                V.EVIDENCE_VERSION_MISMATCH,
                f"{c.limit_id}: evidence_version {c.evidence_version!r} != policy {rule.expected_evidence_version!r}",
            )
        if c.observed_at_utc > at:
            raise _rfail(
                V.FUTURE_LIMIT_EVIDENCE,
                f"{c.limit_id}: observed_at_utc {c.observed_at_utc.isoformat()} is after assessed_at_utc",
            )
        if (at - c.observed_at_utc).total_seconds() > min(c.max_evidence_age_seconds, rule.max_age_seconds):
            stale_evidence = True

    inst_ver = verify_instrument_specification(prediction, registry)
    snap_ver = verify_snapshot_provenance(
        prediction,
        snapshot_resolver,
        instrument_verification=inst_ver,
        calendar=calendar,
    )
    label_ver = verify_label_definition_provenance(prediction, label_resolver)
    art_ver = verify_prediction_artifacts(prediction, artifact_resolver)
    ev_ver = verify_risk_evidence(
        prediction,
        checks,
        assessed_at_utc=at,
        evidence_policy=policy,
        evidence_resolver=evidence_resolver,
    )
    session = verify_session_with_calendar(prediction, calendar, instrument_verification=inst_ver)

    reasons: List[R] = []
    if prediction.direction is Direction.NO_TRADE:
        status = RiskStatus.NOT_APPLICABLE
    else:
        if not prediction.is_live_faithful:
            reasons.append(R.RESEARCH_ONLY_PREDICTION)
        if state.state is PredictionState.EXPIRED or at >= prediction.expires_at_utc:
            reasons.append(R.PREDICTION_EXPIRED)
        elif state.state is PredictionState.INVALIDATED:
            reasons.append(R.PREDICTION_INVALIDATED)
        if state.evaluated_at_utc <= at and (at - state.evaluated_at_utc).total_seconds() > max_state_age_seconds:
            reasons.append(R.STALE_PREDICTION_STATE)
        if not inst_ver.is_verified:
            reasons.append(R.INSTRUMENT_SPEC_UNVERIFIED)
        if not snap_ver.is_verified:
            reasons.append(R.SNAPSHOT_PROVENANCE_UNVERIFIED)
        if not label_ver.is_verified:
            reasons.append(R.LABEL_DEFINITION_UNVERIFIED)
        if not ev_ver.is_verified:
            reasons.append(R.LIMIT_EVIDENCE_UNVERIFIED)
        if not policy_ver.is_verified:
            reasons.append(R.RISK_POLICY_UNVERIFIED)
        if not art_ver.is_verified:
            reasons.append(R.ARTIFACT_PROVENANCE_UNVERIFIED)
        if session is SessionVerification.UNVERIFIED:
            reasons.append(R.SESSION_UNVERIFIED)
        if not _probabilities_calibrated(prediction):
            reasons.append(R.UNCALIBRATED_PROBABILITIES)
        if prediction.expected_net_r.status is not NetRStatus.AVAILABLE:
            reasons.append(R.EXPECTED_NET_R_UNAVAILABLE)
        if stale_evidence:
            reasons.append(R.STALE_LIMIT_EVIDENCE)
        kinds = {c.limit_kind for c in checks}
        if HARD_CONTROLS - kinds:
            reasons.append(R.POLICY_REJECTION)       # a hard control was not evaluated: fail closed
        for c in checks:
            if c.result is CheckResult.FAIL:
                covered = (not c.is_hard_control) and any(
                    c.limit_id in o.overridden_limit_ids and o.granted_at_utc <= at < o.expires_at_utc for o in ovs)
                if not covered:
                    reasons.append(REJECTION_FOR_LIMIT[c.limit_kind])
        reasons.extend(policy_rejections)
        reasons = list(dict.fromkeys(reasons))
        status = RiskStatus.REJECTED if reasons else RiskStatus.APPROVED

    calibrated = _probabilities_calibrated(prediction)
    final_overrides: Tuple[RiskOverride, ...] = ovs if status is not RiskStatus.NOT_APPLICABLE else ()
    rejection_tuple = tuple(reasons)
    draft = object.__new__(RiskAssessment)
    for name, val in (
        ("contract_version", RISK_ASSESSMENT_CONTRACT_VERSION),
        ("risk_assessment_id", "0" * 64),
        ("prediction_id", prediction.prediction_id),
        ("instrument_id", prediction.instrument_id),
        ("prediction_direction", prediction.direction),
        ("prediction_usage_class", prediction.usage_class),
        ("prediction_expected_net_r_status", prediction.expected_net_r.status),
        ("prediction_probabilities_calibrated", calibrated),
        ("prediction_expires_at_utc", prediction.expires_at_utc),
        ("prediction_state_id", state.state_id),
        ("prediction_state", state.state),
        ("prediction_state_evaluated_at_utc", state.evaluated_at_utc),
        ("max_state_age_seconds", max_state_age_seconds),
        ("instrument_verification", inst_ver.status),
        ("snapshot_verification", snap_ver.status),
        ("label_verification", label_ver.status),
        ("evidence_verification", ev_ver.status),
        ("policy_verification", policy_ver.status),
        ("artifact_verification", art_ver.status),
        ("session_verification", session),
        ("evidence_policy", policy),
        ("risk_policy_id", risk_policy_id),
        ("risk_policy_version", risk_policy_version),
        ("risk_policy_sha256", policy_ver.policy_sha256),
        ("assessed_at_utc", at),
        ("status", status),
        ("rejection_reasons", rejection_tuple),
        ("limit_checks", checks),
        ("overrides", final_overrides),
        ("notes", notes),
    ):
        object.__setattr__(draft, name, _check(RiskAssessment.FIELDS[name], val, f"RiskAssessment.{name}"))
    return RiskAssessment(
        contract_version=RISK_ASSESSMENT_CONTRACT_VERSION,
        risk_assessment_id=content_id(draft, "risk_assessment_id"),
        prediction_id=prediction.prediction_id,
        instrument_id=prediction.instrument_id,
        prediction_direction=prediction.direction,
        prediction_usage_class=prediction.usage_class,
        prediction_expected_net_r_status=prediction.expected_net_r.status,
        prediction_probabilities_calibrated=calibrated,
        prediction_expires_at_utc=prediction.expires_at_utc,
        prediction_state_id=state.state_id,
        prediction_state=state.state,
        prediction_state_evaluated_at_utc=state.evaluated_at_utc,
        max_state_age_seconds=max_state_age_seconds,
        instrument_verification=inst_ver.status,
        snapshot_verification=snap_ver.status,
        label_verification=label_ver.status,
        evidence_verification=ev_ver.status,
        policy_verification=policy_ver.status,
        artifact_verification=art_ver.status,
        session_verification=session,
        evidence_policy=policy,
        risk_policy_id=risk_policy_id,
        risk_policy_version=risk_policy_version,
        risk_policy_sha256=policy_ver.policy_sha256,
        assessed_at_utc=at,
        status=status,
        rejection_reasons=rejection_tuple,
        limit_checks=checks,
        overrides=final_overrides,
        notes=notes,
    )


def verify_risk_assessment(
    assessment: RiskAssessment,
    prediction: Prediction,
    state: PredictionStateRecord,
    *,
    calendar: Any = None,
    registry: Any = None,
    snapshot_resolver: Any = None,
    label_resolver: Any = None,
    evidence_resolver: Any = None,
    policy_resolver: Any = None,
    artifact_resolver: Any = None,
    expected_policy: Optional[TrustedRiskPolicy] = None,
    expected_evidence_policy: Optional[RiskEvidencePolicy] = None,
) -> None:
    """Re-verify state, authoritative spec/snapshot/label/risk-evidence/policy/calendar provenance, and status."""
    if not isinstance(assessment, RiskAssessment):
        raise _rfail(V.INVALID_TYPE, "assessment must be a RiskAssessment")
    if assessment.prediction_id != prediction.prediction_id or state.prediction_id != prediction.prediction_id:
        raise _rfail(V.PREDICTION_MISMATCH, "assessment, state and prediction ids differ")
    if assessment.prediction_state_id != state.state_id:
        raise _rfail(V.STATE_MISMATCH, "the assessment is bound to a different prediction state record")
    if expected_evidence_policy is not None and assessment.evidence_policy != expected_evidence_policy:
        raise _rfail(V.RISK_POLICY_MISMATCH, "assessment.evidence_policy does not match expected_evidence_policy")

    derived = assess_prediction(
        prediction, state,
        risk_policy_id=assessment.risk_policy_id,
        risk_policy_version=assessment.risk_policy_version,
        assessed_at_utc=assessment.assessed_at_utc,
        limit_checks=assessment.limit_checks,
        overrides=assessment.overrides,
        calendar=calendar,
        registry=registry,
        snapshot_resolver=snapshot_resolver,
        label_resolver=label_resolver,
        evidence_resolver=evidence_resolver,
        policy_resolver=policy_resolver,
        artifact_resolver=artifact_resolver,
        expected_policy=expected_policy,
        evidence_policy=assessment.evidence_policy,
        max_state_age_seconds=assessment.max_state_age_seconds,
        notes=assessment.notes,
    )
    for name in (
        "instrument_id", "prediction_direction", "prediction_usage_class", "prediction_expected_net_r_status",
        "prediction_probabilities_calibrated", "prediction_expires_at_utc", "prediction_state",
        "prediction_state_evaluated_at_utc", "instrument_verification", "snapshot_verification",
        "label_verification", "evidence_verification", "policy_verification", "artifact_verification",
        "risk_policy_sha256", "session_verification",
    ):
        if getattr(assessment, name) != getattr(derived, name):
            raise _rfail(V.PREDICTION_MISMATCH, f"assessment.{name} does not match the authoritative prediction/state/provenance/policy")
    recorded = set(assessment.rejection_reasons)
    if not set(derived.rejection_reasons) <= recorded:
        raise _rfail(V.INVALID_RISK_ASSESSMENT, "the assessment omits rejection reasons the contract derives")
    if derived.status is RiskStatus.NOT_APPLICABLE:
        expected = RiskStatus.NOT_APPLICABLE
    else:
        expected = RiskStatus.REJECTED if recorded else RiskStatus.APPROVED   # extra reasons = external policy rejections
    if assessment.status is not expected:
        raise _rfail(V.INVALID_RISK_ASSESSMENT, f"recorded status {assessment.status.value} is not the derived {expected.value}")


def is_execution_eligible(
    prediction: Prediction,
    state: PredictionStateRecord,
    assessment: RiskAssessment,
    *,
    calendar: Any = None,
    registry: Any = None,
    snapshot_resolver: Any = None,
    label_resolver: Any = None,
    evidence_resolver: Any = None,
    policy_resolver: Any = None,
    artifact_resolver: Any = None,
    expected_policy: Optional[TrustedRiskPolicy] = None,
    expected_evidence_policy: Optional[RiskEvidencePolicy] = None,
) -> bool:
    """True only for an APPROVED assessment of a VALID, LIVE_FAITHFUL, LONG/SHORT prediction verified end-to-end."""
    if policy_resolver is None and expected_policy is None:
        return False
    try:
        verify_risk_assessment(
            assessment, prediction, state,
            calendar=calendar, registry=registry, snapshot_resolver=snapshot_resolver,
            label_resolver=label_resolver, evidence_resolver=evidence_resolver,
            policy_resolver=policy_resolver, artifact_resolver=artifact_resolver,
            expected_policy=expected_policy,
            expected_evidence_policy=expected_evidence_policy,
        )
    except PredictionContractError:
        return False
    return (
        assessment.status is RiskStatus.APPROVED
        and prediction.direction is not Direction.NO_TRADE
        and state.state is PredictionState.VALID
        and prediction.is_live_faithful
        and assessment.instrument_verification is VerificationStatus.VERIFIED
        and assessment.snapshot_verification is VerificationStatus.VERIFIED
        and assessment.label_verification is VerificationStatus.VERIFIED
        and assessment.evidence_verification is VerificationStatus.VERIFIED
        and assessment.policy_verification is VerificationStatus.VERIFIED
        and assessment.artifact_verification is VerificationStatus.VERIFIED
        and assessment.assessed_at_utc < prediction.expires_at_utc
    )
