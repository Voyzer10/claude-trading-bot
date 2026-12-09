"""H5 Gate 2C orchestrator execution contract (R-03 remediation; contract layer only, NOT an authorisation).

R-03 (``h5_pre_gate2c_independent_audit_v1/07_REMAINING_RISKS_AND_DATA_PREREQUISITES.md``): the single-candidate
evaluator defaults to ``use_verified_session_book=False`` / ``expected_session_intervals_utc=None`` for isolated unit
contracts, so a Gate 2C historical caller must explicitly enable verified session bounds for every historical trading
day. This module is that caller-side contract:

* :class:`Gate2CExecutionContract` + :func:`validate_gate2c_execution_contract` fail closed on any invalid or
  incomplete contract (exact ``bool`` flags only, frozen spec/simulator/policy identity, DEVELOPMENT partition,
  supported exchanges, pre-2026 window inside the approved H5 development window, and every window year covered by a
  *verified* exchange calendar).
* :meth:`Gate2COrchestrator.build_candidate_call_kwargs` forces ``use_verified_session_book=True``,
  ``expected_session_intervals_utc=None`` and ``session_calendar_verified=True`` and refuses any caller override.
* :meth:`Gate2COrchestrator.evaluate_candidate` additionally refuses to run without a verified append-only owner
  authorisation record bound to the exact contract hash. The only such record is owner_resolution_v3_10
  (H5-GATE2C-D1-EXPLORATORY-AUTH-V1, 2026-12-08): one bounded exploratory D1 run; Gate 2D stays unauthorised.

Zero loaders, scanners, persistence, CLI entrypoints or historical runs live here.
"""
from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, FrozenSet, Mapping, Optional

from .models import SIMULATOR_VERSION, SPEC_ID, H5SyntheticEvaluationResult, SyntheticContractValidationError, sha256_canonical
from .price_policy import POLICY_ID
from .quarantine import HISTORICAL_END_DATE, HISTORICAL_START_DATE, SUPPORTED_EXCHANGES
from .synthetic_execution import evaluate_single_candidate_contract
from . import DEVELOPMENT_CUTOFF_UTC

GATE2C_ORCHESTRATOR_CONTRACT_VERSION = "h5-gate2c-orchestrator-contract-1.0.0"
GATE2C_AUTHORIZATION_SCOPE = "GATE_2C_EXPLORATORY"
REQUIRED_PARTITION = "DEVELOPMENT"

# Append-only owner governance root; only records inside ``owner_resolution_*`` sub-directories can authorise.
GOVERNANCE_ROOT: Path = Path(__file__).resolve().parents[2] / "local_market_data" / "h5_research_design_v1"

# Keys the orchestrator owns; a caller may never supply them.
_ORCHESTRATOR_OWNED_KWARGS = frozenset({"use_verified_session_book", "expected_session_intervals_utc",
                                        "session_calendar_verified", "candidate"})
_BOOL_FIELDS = ("use_verified_session_book", "session_calendar_verified", "allow_caller_session_intervals")


class Gate2CContractError(SyntheticContractValidationError):
    """Invalid or incomplete Gate 2C execution contract or call (fail closed)."""


class Gate2CNotAuthorizedError(RuntimeError):
    """Gate 2C execution attempted without a verified append-only owner authorisation bound to the contract."""


@dataclass(frozen=True)
class Gate2CExecutionContract:
    spec_id: str
    simulator_version: str
    price_policy_id: str
    partition: str
    exchanges: FrozenSet[str]
    window_start_date: date
    window_end_date: date
    use_verified_session_book: bool
    session_calendar_verified: bool
    allow_caller_session_intervals: bool
    orchestrator_contract_version: str = GATE2C_ORCHESTRATOR_CONTRACT_VERSION

    def to_canonical_dict(self) -> dict:
        return {
            "spec_id": self.spec_id,
            "simulator_version": self.simulator_version,
            "price_policy_id": self.price_policy_id,
            "partition": self.partition,
            "exchanges": sorted(self.exchanges) if isinstance(self.exchanges, (set, frozenset)) else self.exchanges,
            "window_start_date": self.window_start_date.isoformat() if isinstance(self.window_start_date, date) else self.window_start_date,
            "window_end_date": self.window_end_date.isoformat() if isinstance(self.window_end_date, date) else self.window_end_date,
            "use_verified_session_book": self.use_verified_session_book,
            "session_calendar_verified": self.session_calendar_verified,
            "allow_caller_session_intervals": self.allow_caller_session_intervals,
            "orchestrator_contract_version": self.orchestrator_contract_version,
        }

    @property
    def sha256(self) -> str:
        return sha256_canonical(self.to_canonical_dict())


def default_gate2c_execution_contract(
    *,
    exchanges: FrozenSet[str] = SUPPORTED_EXCHANGES,
    window_start_date: date = HISTORICAL_START_DATE,
    window_end_date: date = HISTORICAL_END_DATE,
) -> Gate2CExecutionContract:
    """The only contract shape R-03 accepts: verified session book on, caller intervals off."""
    return Gate2CExecutionContract(
        spec_id=SPEC_ID,
        simulator_version=SIMULATOR_VERSION,
        price_policy_id=POLICY_ID,
        partition=REQUIRED_PARTITION,
        exchanges=frozenset(exchanges),
        window_start_date=window_start_date,
        window_end_date=window_end_date,
        use_verified_session_book=True,
        session_calendar_verified=True,
        allow_caller_session_intervals=False,
    )


def _verified_years(exchange: str) -> FrozenSet[int]:
    from ..calendars.us_equity import USEquityCalendarAdapter

    return frozenset(USEquityCalendarAdapter(calendar_id=exchange).inner.verified_years)


def validate_gate2c_execution_contract(contract: Any) -> Gate2CExecutionContract:
    """Fail closed on any invalid or incomplete Gate 2C execution contract. Returns the contract unchanged."""
    if type(contract) is not Gate2CExecutionContract:
        raise Gate2CContractError(f"Gate2CExecutionContract required, got {type(contract).__name__}")
    for f in fields(contract):
        if getattr(contract, f.name) is None:
            raise Gate2CContractError(f"incomplete contract: {f.name} is None")
    for name in _BOOL_FIELDS:
        if type(getattr(contract, name)) is not bool:
            raise Gate2CContractError(f"{name} must be an exact bool, got {type(getattr(contract, name)).__name__}")
    # R-03 core: verified session bounds for every historical trading day; no caller-supplied intervals.
    if contract.use_verified_session_book is not True:
        raise Gate2CContractError("R-03: Gate 2C requires use_verified_session_book=True")
    if contract.session_calendar_verified is not True:
        raise Gate2CContractError("R-03: Gate 2C requires session_calendar_verified=True")
    if contract.allow_caller_session_intervals is not False:
        raise Gate2CContractError("R-03: caller-supplied expected_session_intervals_utc are not permitted in Gate 2C")
    if contract.orchestrator_contract_version != GATE2C_ORCHESTRATOR_CONTRACT_VERSION:
        raise Gate2CContractError(f"unknown orchestrator_contract_version {contract.orchestrator_contract_version!r}")
    if contract.spec_id != SPEC_ID:
        raise Gate2CContractError(f"spec_id {contract.spec_id!r} != frozen {SPEC_ID!r}")
    if contract.simulator_version != SIMULATOR_VERSION:
        raise Gate2CContractError(f"simulator_version {contract.simulator_version!r} != frozen {SIMULATOR_VERSION!r}")
    if contract.price_policy_id != POLICY_ID:
        raise Gate2CContractError(f"price_policy_id {contract.price_policy_id!r} != frozen {POLICY_ID!r}")
    if contract.partition != REQUIRED_PARTITION:
        raise Gate2CContractError(f"partition {contract.partition!r} forbidden; only {REQUIRED_PARTITION} permitted")
    if type(contract.exchanges) is not frozenset or not contract.exchanges:
        raise Gate2CContractError("exchanges must be a non-empty frozenset")
    unsupported = sorted(e for e in contract.exchanges if not isinstance(e, str) or e not in SUPPORTED_EXCHANGES)
    if unsupported:
        raise Gate2CContractError(f"unsupported exchanges {unsupported!r}")
    for name in ("window_start_date", "window_end_date"):
        v = getattr(contract, name)
        if type(v) is not date:
            raise Gate2CContractError(f"{name} must be a datetime.date (not datetime/str), got {type(v).__name__}")
    s, e = contract.window_start_date, contract.window_end_date
    if s > e:
        raise Gate2CContractError(f"window_start_date {s} after window_end_date {e}")
    if e >= DEVELOPMENT_CUTOFF_UTC.date():
        raise Gate2CContractError(f"window_end_date {e} enters the 2026+ sealed holdout")
    if s < HISTORICAL_START_DATE or e > HISTORICAL_END_DATE:
        raise Gate2CContractError(
            f"window {s}..{e} outside the approved H5 development window {HISTORICAL_START_DATE}..{HISTORICAL_END_DATE}"
        )
    for ex in sorted(contract.exchanges):
        missing = [y for y in range(s.year, e.year + 1) if y not in _verified_years(ex)]
        if missing:
            raise Gate2CContractError(f"R-03: {ex} calendar is not verified for years {missing}")
    return contract


@dataclass(frozen=True)
class Gate2COwnerAuthorization:
    record_path: str
    record_sha256: str
    resolution_id: str
    contract_sha256: str


def load_gate2c_owner_authorization(record_path: str | Path, contract: Gate2CExecutionContract) -> Gate2COwnerAuthorization:
    """Load and verify an append-only owner Gate 2C authorisation record bound to ``contract`` (fail closed)."""
    validate_gate2c_execution_contract(contract)
    p = Path(record_path).resolve()
    root = GOVERNANCE_ROOT.resolve()
    try:
        rel = p.relative_to(root)
    except ValueError:
        raise Gate2CNotAuthorizedError(f"authorisation record {p} is outside the owner governance root") from None
    if len(rel.parts) < 2 or not rel.parts[0].startswith("owner_resolution_"):
        raise Gate2CNotAuthorizedError("authorisation record must live in an owner_resolution_* directory")
    if not p.is_file():
        raise Gate2CNotAuthorizedError(f"authorisation record {p} does not exist")
    raw = p.read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Gate2CNotAuthorizedError(f"authorisation record is not valid JSON: {exc}") from exc
    if not isinstance(doc, Mapping):
        raise Gate2CNotAuthorizedError("authorisation record must be a JSON object")
    authorizes = doc.get("authorizes")
    if not isinstance(authorizes, list) or GATE2C_AUTHORIZATION_SCOPE not in authorizes:
        raise Gate2CNotAuthorizedError(f"record does not authorise {GATE2C_AUTHORIZATION_SCOPE}")
    excluded = doc.get("does_not_authorize") or []
    if not isinstance(excluded, list) or GATE2C_AUTHORIZATION_SCOPE in excluded:
        raise Gate2CNotAuthorizedError(f"record explicitly excludes {GATE2C_AUTHORIZATION_SCOPE}")
    if doc.get("owner_approved") is not True:
        raise Gate2CNotAuthorizedError("record is not owner_approved=true")
    if doc.get("gate2c_execution_contract_sha256") != contract.sha256:
        raise Gate2CNotAuthorizedError("record is not bound to this exact Gate 2C execution contract (sha256 mismatch)")
    rid = doc.get("resolution_id")
    if not isinstance(rid, str) or not rid.strip():
        raise Gate2CNotAuthorizedError("record lacks a resolution_id")
    return Gate2COwnerAuthorization(record_path=str(p), record_sha256=hashlib.sha256(raw).hexdigest(),
                                    resolution_id=rid, contract_sha256=contract.sha256)


def find_gate2c_owner_authorizations(root: Optional[Path] = None) -> list[str]:
    """Read-only scan: owner_resolution_* JSON records that list GATE_2C_EXPLORATORY under ``authorizes``."""
    base = (root or GOVERNANCE_ROOT)
    hits: list[str] = []
    if not base.is_dir():
        return hits
    for d in sorted(base.glob("owner_resolution_*")):
        for f in sorted(d.rglob("*.json")):
            try:
                doc = json.loads(f.read_text("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(doc, Mapping) and isinstance(doc.get("authorizes"), list) and GATE2C_AUTHORIZATION_SCOPE in doc["authorizes"]:
                hits.append(str(f))
    return hits


class Gate2COrchestrator:
    """Caller-side Gate 2C contract enforcement around the single-candidate evaluator (R-03)."""

    def __init__(
        self,
        contract: Gate2CExecutionContract,
        *,
        authorization: Optional[Gate2COwnerAuthorization] = None,
        evaluator: Callable[..., H5SyntheticEvaluationResult] = evaluate_single_candidate_contract,
    ) -> None:
        self.contract = validate_gate2c_execution_contract(contract)
        self._authorization = authorization
        self._evaluator = evaluator
        self._allowed_kwargs = frozenset(inspect.signature(evaluate_single_candidate_contract).parameters)

    @property
    def authorized(self) -> bool:
        a = self._authorization
        return type(a) is Gate2COwnerAuthorization and a.contract_sha256 == self.contract.sha256

    def build_candidate_call_kwargs(self, **caller_kwargs: Any) -> dict:
        """Return evaluator kwargs with verified session bounds forced on; refuse any override or unknown key."""
        owned = sorted(set(caller_kwargs) & _ORCHESTRATOR_OWNED_KWARGS)
        if owned:
            raise Gate2CContractError(f"R-03: caller may not supply orchestrator-owned arguments {owned}")
        unknown = sorted(set(caller_kwargs) - self._allowed_kwargs)
        if unknown:
            raise Gate2CContractError(f"unknown evaluator arguments {unknown}")
        for req in ("day_bars", "flat_ts_utc", "dev_data_end_utc"):
            if req not in caller_kwargs:
                raise Gate2CContractError(f"incomplete call: {req} is required")
        return {
            **caller_kwargs,
            "use_verified_session_book": True,
            "expected_session_intervals_utc": None,
            "session_calendar_verified": True,
        }

    def _check_candidate_scope(self, candidate: Any) -> None:
        get = candidate.get if isinstance(candidate, Mapping) else (lambda k, d=None: getattr(candidate, k, d))
        ex = get("exchange")
        if ex not in self.contract.exchanges:
            raise Gate2CContractError(f"candidate exchange {ex!r} outside contract exchanges")
        td = get("trading_date")
        if isinstance(td, str):
            td = date.fromisoformat(td)
        if type(td) is not date:
            raise Gate2CContractError("candidate trading_date must be a date")
        if not (self.contract.window_start_date <= td <= self.contract.window_end_date):
            raise Gate2CContractError(f"candidate trading_date {td} outside contract window")
        if get("partition", REQUIRED_PARTITION) != REQUIRED_PARTITION:
            raise Gate2CContractError("candidate partition must be DEVELOPMENT")

    def evaluate_candidate(self, candidate: Any, **caller_kwargs: Any) -> H5SyntheticEvaluationResult:
        if not self.authorized:
            raise Gate2CNotAuthorizedError(
                "Gate 2C is NOT AUTHORIZED: no verified append-only owner authorisation bound to this contract "
                "(owner_resolution_v3_8/v3_9 explicitly exclude Gate 2C)"
            )
        validate_gate2c_execution_contract(self.contract)
        self._check_candidate_scope(candidate)
        kwargs = self.build_candidate_call_kwargs(**caller_kwargs)
        return self._evaluator(candidate=candidate, **kwargs)
