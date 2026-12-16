"""PowerShell-friendly foreground CLI for the reviewed Alpaca Downloader V2 bounded historical SIP pilot.

Supports:
- ``--preflight``: non-mutating, offline governance, credential-presence, and plan verification.
- ``--dry-run``: prints the 8-chunk AAPL/ABBV/FB/LIN plan, budget, rate caps, and exact O-2/G6/G12 status without
  network requests or creating the persistent output directory.
- Foreground execution: enforces fail-closed O-2 storage authorization, G6 account entitlement confirmation, and G12
  launch sign-off BEFORE touching disk or issuing any Alpaca HTTP request, then executes ``IngestionRun`` chunk by
  chunk with unbuffered live progress across symbols, chunks, requests, rate-limiter state, retries, throughput, and
  checkpoint/resume state.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple

from ..calendars.verified_schedules import build_verified_us_equity_calendar
from ..ingestion.run import IngestionRun
from ..ingestion.store import OWNER_AUTH_REF_PATTERN, validate_owner_authorization_ref
from ..providers.account_rate_limit import (
    ACCOUNT_HARD_MAX_PER_MINUTE,
    DEFAULT_STATE_DIR_ENV,
    AccountLimitConfig,
    AlpacaAccountRateGate,
)
from ..providers.alpaca_adapter import AlpacaBarsAdapter, alpaca_basic_descriptor
from ..providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ..providers.contracts import HoldoutAccessError, LicenceError, ProviderPolicyError, RequestValidationError
from ..providers.o2_authorization import (
    O2_DEFAULT_AUTH_REL_PATH,
    O2VerificationResult,
    verify_o2_authorization,
)
from ..providers.pilot_roster import NEGATIVE_CONTROLS, ROSTER_ROLES, pilot_resolver
from ..providers.pilot_wiring import (
    chunk_request,
    open_plan_budget,
    plan_run_id,
    verify_pilot_stack,
)
from ..providers.rate_limit import RateLimiterRegistry
from ..providers.request_budget import MAX_HTTP_REQUESTS, PersistentRequestBudget
from ..providers.request_plan import PilotRequestPlan, build_pilot_plan, phase2_4_pilot_windows
from ..us import (
    AlpacaCredential,
    AlpacaDataClient,
    AlpacaHistoricalStocks,
    inspect_alpaca_credentials,
    resolve_alpaca_credential,
)

UTC = timezone.utc
PILOT_O2_CLI_VERSION = "pilot-o2-cli-1.0.0"
DEFAULT_OUTPUT_DIR = r"E:\trading-bot\pilot_storage_o2_pending"
PILOT_ROSTER_SYMBOLS: Tuple[str, ...] = ("AAPL", "ABBV", "FB", "LIN")
PILOT_FEED = "sip"
PILOT_TIMEFRAME = "5m"
PILOT_ADJUSTMENT = "raw"
PILOT_CALENDAR_ID = "XNYS"
PILOT_MAX_REQUESTS = MAX_HTTP_REQUESTS  # 150 hard cap
PILOT_MAX_RPM = ACCOUNT_HARD_MAX_PER_MINUTE  # 100 RPM hard ceiling
# Hard ceiling on the whole pilot output directory (raw envelopes + SQLite store + manifests, including any
# superseded run kept in the same root). 25 MiB under v1.0.0 was below the real footprint: the owner's v1.1.0 re-run
# stopped at 31.3 MB after W1_2016Q1:FB (AAPL/FB 2016 Q1 are ~9.6-9.9k bars each with extended hours). The full
# pilot needs ~32 MB, so the ceiling is 48 MiB (about 1.5x).
PILOT_MAX_MB = 48.0
PILOT_MAX_BYTES = int(PILOT_MAX_MB * 1024 * 1024)
STORAGE_FORMATS: Tuple[str, ...] = ("parquet", "sqlite_normalized", "json_raw_envelope")

_PLACEHOLDER_REFS = frozenset({
    "", "NONE", "NULL", "N/A", "NA", "PENDING", "DRAFT", "PROPOSED", "TBD",
    "UNKNOWN", "UNVERIFIED", "NOT_EXECUTED", "NOT_AUTHORIZED", "PLACEHOLDER",
})
_SECRET_SCRUB_RE = re.compile(
    r"(?i)(APCA-API-(?:KEY|SECRET)(?:-ID)?\s*[:=]\s*\S+|"
    r"\b(?:PK|AK|CK)[A-Z0-9]{12,}\b|"
    r"(?:secret[_-]?key|api[_-]?secret|password|bearer)\s*[:=]\s*\S+)"
)


class GovernanceBlockedError(LicenceError):
    """Raised fail-closed when O-2, G6, or G12 required approvals are absent or unapproved."""


class DownloadSizeLimitError(ProviderPolicyError):
    """Raised when persistent pilot storage reaches or exceeds the PILOT_MAX_MB (48 MiB) safety cap."""


def _sanitize_terminal_text(text: str) -> str:
    return _SECRET_SCRUB_RE.sub("<redacted>", str(text or ""))


def _configure_unbuffered_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(line_buffering=True)
            except Exception:
                pass


def _is_valid_non_placeholder_ref(ref: Optional[str]) -> bool:
    if not isinstance(ref, str):
        return False
    cleaned = ref.strip()
    if len(cleaned) < 4:
        return False
    return cleaned.upper() not in _PLACEHOLDER_REFS


def _normalize_cli_timeframe(raw: str) -> str:
    val = (raw or "").strip()
    if val in ("5m", "5Min", "5min", "5M"):
        return "5m"
    raise RequestValidationError(f"Unsupported bounded pilot timeframe {raw!r}; expected '5Min' / '5m'")


def _is_under_path(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_destination_root(output_dir: Path) -> Path:
    """Reject git repos/worktrees, frozen 2020-2025 archives, or sealed 2026+ paths before touching disk."""
    resolved = output_dir.expanduser().resolve()
    norm = str(resolved).replace("\\", "/").lower()
    repo_root = Path(__file__).resolve().parents[2]
    repo_norm = str(repo_root).replace("\\", "/").lower()
    if norm == repo_norm or norm.startswith(repo_norm + "/"):
        raise ProviderPolicyError(f"Refusing output directory inside repository worktree: {resolved}")
    for anc in (resolved, *resolved.parents):
        if (anc / ".git").exists():
            raise ProviderPolicyError(f"Refusing output directory inside git worktree/repository: {resolved}")
    parts_lower = {p.lower() for p in resolved.parts}
    forbidden_substrings = ("local_market_data", "pilot_sip", "sealed_2026", "holdout")
    for part in forbidden_substrings:
        if part in norm:
            raise ProviderPolicyError(f"Refusing protected/archive output path {resolved!r} (matched {part!r})")
    if "data" in parts_lower:
        raise ProviderPolicyError(f"Refusing protected/archive output path {resolved!r} (matched 'data' directory)")
    for m in re.finditer(r"(?<!\d)(202[6-9]|20[3-9]\d)(?!\d)", norm):
        raise HoldoutAccessError(f"Refusing 2026+ holdout path token {m.group(1)!r} in {resolved!r}")
    return resolved


def resolve_default_o2_paths(
    *,
    o2_auth_arg: Optional[str],
    evidence_base_arg: Optional[str],
) -> Tuple[Optional[Path], Optional[Path]]:
    """Resolve candidate O-2 record and evidence base dir without normalizing away .. or symlinks."""
    base_dir: Optional[Path] = Path(evidence_base_arg).expanduser().resolve() if evidence_base_arg else None
    if o2_auth_arg:
        raw_auth = Path(o2_auth_arg).expanduser()
        if base_dir is None and ".." not in raw_auth.parts and not raw_auth.is_symlink():
            for parent in raw_auth.absolute().parents:
                if parent.name == "local_market_data":
                    base_dir = parent.parent
                    break
        return raw_auth, base_dir

    repo_root = Path(__file__).resolve().parents[2]
    candidates = [repo_root / O2_DEFAULT_AUTH_REL_PATH, repo_root.parent / "claude-trading-bot" / O2_DEFAULT_AUTH_REL_PATH]
    for cand in candidates:
        if cand.exists():
            resolved_cand = cand.resolve()
            resolved_base = base_dir or resolved_cand.parents[3]
            return resolved_cand, resolved_base
    return (repo_root / O2_DEFAULT_AUTH_REL_PATH), base_dir


def _dir_size_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for p in root.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


@dataclass(frozen=True)
class GovernanceCheckResult:
    o2_ok: bool
    o2_detail: str
    o2_result: Optional[O2VerificationResult]
    owner_storage_ok: bool
    owner_storage_detail: str
    owner_storage_ref: Optional[str]
    g6_ok: bool
    g6_detail: str
    g12_ok: bool
    g12_detail: str
    missing_approvals: Tuple[str, ...]

    @property
    def all_approved(self) -> bool:
        return self.o2_ok and self.owner_storage_ok and self.g6_ok and self.g12_ok and not self.missing_approvals


def check_governance_gates(
    *,
    plan: PilotRequestPlan,
    output_dir: Path,
    o2_auth_path: Optional[Path],
    o2_expected_id: Optional[str],
    evidence_base_dir: Optional[Path],
    owner_storage_ref: Optional[str],
    g6_ref: Optional[str],
    g12_ref: Optional[str],
    now_utc: datetime,
) -> GovernanceCheckResult:
    """Evaluate O-2, IngestionStore owner ref, G6 (A1), and G12 fail-closed without creating disk files."""
    missing: List[str] = []

    # 1. O-2 Storage & Retention Authorization
    o2_res: Optional[O2VerificationResult] = None
    o2_ok = False
    o2_detail = "missing O-2 authorization bundle path"
    if o2_auth_path is not None:
        req_start = min(c.window.start_utc for c in plan.chunks)
        req_end = max(c.window.end_utc for c in plan.chunks)
        try:
            o2_res = verify_o2_authorization(
                o2_auth_path,
                now_utc=now_utc,
                expected_authorization_id=o2_expected_id,
                expected_provider="alpaca",
                base_dir=evidence_base_dir,
                requested_feeds=(PILOT_FEED,),
                requested_intervals=(PILOT_TIMEFRAME,),
                requested_adjustments=(PILOT_ADJUSTMENT,),
                request_start_utc=req_start,
                request_end_utc=req_end,
                requested_storage_formats=STORAGE_FORMATS,
                requested_storage_root=output_dir,
            )
            o2_ok = True
            o2_detail = f"APPROVED ({o2_res.authorization_id}; policy={o2_res.retention_policy})"
        except Exception as exc:
            o2_detail = f"{type(exc).__name__}: {_sanitize_terminal_text(str(exc))}"
            missing.append(f"O-2_STORAGE_AUTHORIZATION ({o2_detail})")
    else:
        missing.append("O-2_STORAGE_AUTHORIZATION (no authorization JSON resolved)")

    # 1b. Non-TEMP IngestionStore owner authorization reference check (matches IngestionStore.__init__)
    in_temp = _is_under_path(output_dir, Path(tempfile.gettempdir()))
    cleaned_owner_ref: Optional[str] = owner_storage_ref.strip() if isinstance(owner_storage_ref, str) and owner_storage_ref.strip() else None
    owner_ok = False
    owner_ref_validated: Optional[str] = None
    if cleaned_owner_ref is not None:
        try:
            owner_ref_validated = validate_owner_authorization_ref(cleaned_owner_ref)
            owner_ok = True
            owner_detail = f"APPROVED ({owner_ref_validated})"
        except Exception as exc:
            owner_detail = f"{type(exc).__name__}: {_sanitize_terminal_text(str(exc))}"
            missing.append(f"OWNER_STORAGE_AUTHORIZATION_REF ({owner_detail})")
    elif in_temp:
        owner_ok = True
        owner_detail = "OPTIONAL_TEMP_ROOT (under system TEMP directory)"
    else:
        owner_detail = (
            f"MISSING --owner-storage-ref (non-TEMP persistent store requires {OWNER_AUTH_REF_PATTERN})"
        )
        missing.append("OWNER_STORAGE_AUTHORIZATION_REF")

    # 2. G6 Account Entitlement Verification (A1 probe confirmation reference)
    g6_ok = _is_valid_non_placeholder_ref(g6_ref)
    g6_detail = f"CONFIRMED ({g6_ref.strip()})" if g6_ok else "NOT_EXECUTED / MISSING --g6-ref (A1 account SIP entitlement ref required)"
    if not g6_ok:
        missing.append("G6_ACCOUNT_ENTITLEMENT_A1")

    # 3. G12 Bounded Pilot Launch Authorization
    g12_ok = _is_valid_non_placeholder_ref(g12_ref)
    g12_detail = f"AUTHORIZED ({g12_ref.strip()})" if g12_ok else "NOT_AUTHORIZED / MISSING --g12-ref (explicit G12 pilot launch sign-off required)"
    if not g12_ok:
        missing.append("G12_BOUNDED_PILOT_LAUNCH_AUTHORIZATION")

    return GovernanceCheckResult(
        o2_ok=o2_ok,
        o2_detail=o2_detail,
        o2_result=o2_res,
        owner_storage_ok=owner_ok,
        owner_storage_detail=owner_detail,
        owner_storage_ref=owner_ref_validated,
        g6_ok=g6_ok,
        g6_detail=g6_detail,
        g12_ok=g12_ok,
        g12_detail=g12_detail,
        missing_approvals=tuple(missing),
    )


class _ForegroundProgress:
    """Thread-safe unbuffered progress printer across symbols, chunks, budget, rate gate, retries, and throughput."""

    def __init__(
        self,
        *,
        out: TextIO,
        plan: PilotRequestPlan,
        budget: PersistentRequestBudget,
        gate: AlpacaAccountRateGate,
        client: AlpacaDataClient,
        output_dir: Path,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._out = out
        self._plan = plan
        self._budget = budget
        self._gate = gate
        self._client = client
        self._output_dir = output_dir
        self._clock = clock
        self._started = clock()
        self.total_chunks = len(plan.chunks)
        self.total_symbols = len({c.symbol for c in plan.chunks})
        self.chunks_done = 0
        self.symbols_done = 0
        self.pages_fetched = 0
        self.bars_received = 0
        self.failed_requests = 0
        self._start_bytes = _dir_size_bytes(output_dir)
        self._cur_symbol = "-"
        self._cur_window = "-"
        self._cur_chunk_idx = 0
        self._cur_ckpt = "FRESH"
        self._resume_mode = "RESUME" if budget.consumed > 0 else "FRESH_START"

    def _emit(self, line: str) -> None:
        self._out.write(_sanitize_terminal_text(line) + "\n")
        self._out.flush()

    def _elapsed(self) -> float:
        return max(0.001, self._clock() - self._started)

    def _rate_status(self) -> str:
        try:
            snap = self._gate.snapshot()
            in_win = snap.get("in_window", 0)
            ceil_rpm = snap.get("effective_ceiling", PILOT_MAX_RPM)
            tripped = snap.get("tripped_until", 0.0) > 0
            return f"{in_win}/{ceil_rpm}rpm(tripped={'yes' if tripped else 'no'})"
        except Exception:
            return "unknown"

    def _throughput_str(self) -> str:
        el = self._elapsed()
        bps = self.bars_received / el
        bytes_delta = max(0, _dir_size_bytes(self._output_dir) - self._start_bytes)
        kibs = (bytes_delta / 1024.0) / el
        return f"{bps:.1f} bars/s, {kibs:.1f} KiB/s"

    def log_header(self, msg: str) -> None:
        self._emit(msg)

    def on_chunk_start(self, *, idx: int, chunk: Any, sym_done: int) -> None:
        self._cur_symbol = chunk.symbol
        self._cur_window = f"{chunk.window.window_id}({chunk.window.start_utc.date().isoformat()}..{chunk.window.end_utc.date().isoformat()})"
        self._cur_chunk_idx = idx
        self._cur_ckpt = "PENDING"
        self.symbols_done = sym_done
        self._emit(
            f"[pilot][CHUNK_START] elapsed={self._elapsed():.2f}s sym={self._cur_symbol} "
            f"symbols={self.symbols_done}/{self.total_symbols} window={self._cur_window} "
            f"chunk={self._cur_chunk_idx}/{self.total_chunks} pages={self.pages_fetched} "
            f"bars={self.bars_received} req={self._budget.consumed}/{self._budget.max_requests} "
            f"rate={self._rate_status()} retries={self._client.retry_count} "
            f"failed={self.failed_requests} throughput=({self._throughput_str()}) "
            f"ckpt={self._cur_ckpt} resume={self._resume_mode}"
        )

    def on_fetch_event(self, event_name: str, fp: str) -> None:
        self._cur_ckpt = event_name.upper()
        self._emit(
            f"[pilot][EVENT] elapsed={self._elapsed():.2f}s sym={self._cur_symbol} "
            f"window={self._cur_window} chunk={self._cur_chunk_idx}/{self.total_chunks} "
            f"ckpt={self._cur_ckpt} fp={fp[:12]} req={self._budget.consumed}/{self._budget.max_requests} "
            f"rate={self._rate_status()} retries={self._client.retry_count} resume={self._resume_mode}"
        )

    def on_chunk_done(
        self,
        *,
        symbol: str,
        status: str,
        bars_in_chunk: int,
        pages_in_chunk: int,
        failed_in_chunk: int,
        sym_done: int,
        negative_control: bool,
    ) -> None:
        self.chunks_done += 1
        self.symbols_done = sym_done
        self.pages_fetched += pages_in_chunk
        self.bars_received += bars_in_chunk
        self.failed_requests += failed_in_chunk
        self._cur_ckpt = status
        res_state = (
            "SKIPPED_FROM_CKPT"
            if status == "SKIPPED_ALREADY_COMPLETE"
            else ("REPAIRED_FROM_LEDGER" if status == "REPAIRED_FROM_LEDGER" else self._resume_mode)
        )
        neg_tag = " role=NEGATIVE_CONTROL_UNCOMMITTED" if negative_control else ""
        self._emit(
            f"[pilot][CHUNK_DONE] elapsed={self._elapsed():.2f}s sym={symbol}{neg_tag} "
            f"symbols={self.symbols_done}/{self.total_symbols} window={self._cur_window} "
            f"chunk={self.chunks_done}/{self.total_chunks} pages={self.pages_fetched} "
            f"bars={self.bars_received} req={self._budget.consumed}/{self._budget.max_requests} "
            f"rate={self._rate_status()} retries={self._client.retry_count} "
            f"failed={self.failed_requests} throughput=({self._throughput_str()}) "
            f"ckpt={self._cur_ckpt} resume={res_state}"
        )


def build_pilot_request_plan(budget: int = PILOT_MAX_REQUESTS) -> PilotRequestPlan:
    cal = build_verified_us_equity_calendar(calendar_id=PILOT_CALENDAR_ID)
    return build_pilot_plan(
        PILOT_ROSTER_SYMBOLS,
        phase2_4_pilot_windows(),
        calendar=cal,
        calendar_id=PILOT_CALENDAR_ID,
        timeframe=PILOT_TIMEFRAME,
        feed=PILOT_FEED,
        adjustment=PILOT_ADJUSTMENT,
        max_retries=2,
        budget=budget,
    )


def _format_plan_and_governance_summary(
    *,
    mode: str,
    plan: PilotRequestPlan,
    output_dir: Path,
    gov: GovernanceCheckResult,
    cred_report: Mapping[str, str],
    max_rpm: int,
    max_bytes: int,
    o2_auth_path: Optional[Path],
) -> str:
    lines = [
        f"=== ALPACA BOUNDED HISTORICAL SIP PILOT ({mode}) ===",
        f"Plan Version      : {plan.version} (sha256={plan.sha256[:16]}...)",
        f"Plan Validity     : TECHNICALLY_VALID (execution_authorized={str(gov.all_approved).lower()})",
        f"Roster (4)        : AAPL (pos), ABBV (pos), FB (pos_asof_sensitive), LIN (negative_control)",
        f"Feed / TF / Adj   : feed={plan.feed} | timeframe=5Min ({plan.timeframe}) | adjustment={plan.adjustment} | asof=MANDATORY",
        f"Chunks (8)        : {len(plan.chunks)} | expected_http_requests={plan.expected_requests} | worst_case={plan.worst_case_requests} | hard_budget={plan.budget}",
        f"Rate / Size Caps  : max_rpm={max_rpm}/min (hard<=100 RPM) | max_download_bytes={max_bytes // (1024 * 1024)} MiB | holdout_cutoff=2026-01-01",
        f"Output Directory  : {output_dir} (exists={output_dir.exists()})",
        f"Credential Status : {json.dumps(dict(sorted(cred_report.items())))}",
        f"O-2 Auth Path     : {o2_auth_path if o2_auth_path else '<none>'}",
        f"Gate O-2 Storage  : {gov.o2_detail}",
        f"Gate Store Owner  : {gov.owner_storage_detail}",
        f"Gate G6  Entitle  : {gov.g6_detail}",
        f"Gate G12 Launch   : {gov.g12_detail}",
        "Planned Chunks:",
    ]
    for c in plan.chunks:
        role = ROSTER_ROLES[c.symbol]
        lines.append(
            f"  - {c.chunk_id:<18} role={role:<22} range=[{c.window.start_utc.isoformat()}, {c.window.end_utc.isoformat()}) "
            f"asof={c.window.asof.isoformat()} sessions={c.sessions} exp_bars={c.expected_bars} page_cap={c.page_cap}"
        )
    if gov.missing_approvals:
        lines.append("BLOCKERS (Execution Refused Until Resolved):")
        for item in gov.missing_approvals:
            lines.append(f"  * MISSING: {item}")
    else:
        lines.append("ALL GOVERNANCE GATES VERIFIED: Authorized for bounded pilot execution.")
    return "\n".join(lines)


def _inspect_paper_key_status(
    cred_report: Mapping[str, str],
    credential_override: Optional[AlpacaCredential],
) -> Optional[str]:
    """Check without exposing secrets whether any resolved active credential violates paper-trading-only."""
    if credential_override is not None:
        return None if credential_override.is_paper else "LIVE_BROKERAGE_KEY_REFUSED"
    if any(v == "PRESENT" for v in cred_report.values()):
        try:
            cred = resolve_alpaca_credential()
            return None if cred.is_paper else "LIVE_BROKERAGE_KEY_REFUSED"
        except Exception as exc:
            return f"UNUSABLE_CREDENTIAL ({type(exc).__name__})"
    return None


def _ensure_paper_trading_key_only(cred: AlpacaCredential) -> None:
    """Enforce paper-trading-only environment for any metadata/trading-host credential use."""
    if not cred.is_paper:
        raise ProviderPolicyError(
            "Paper-trading-only enforcement: live brokerage key prefix refused; configure a paper (PK...) credential."
        )


def run_pilot_o2_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    sleeper: Callable[[float], None] = time.sleep,
    transport_override: Optional[Any] = None,
    credential_override: Optional[AlpacaCredential] = None,
    env_limiter_dir_override: Optional[Path] = None,
) -> int:
    _configure_unbuffered_console()
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = argparse.ArgumentParser(
        prog="python -m ml_data.pipeline.pilot_o2_cli",
        description="Foreground CLI for the reviewed Alpaca Downloader V2 bounded AAPL/ABBV/FB/LIN historical SIP pilot.",
    )
    parser.add_argument("--preflight", action="store_true", help="Run read-only governance, credential, and plan preflight only")
    parser.add_argument("--dry-run", action="store_true", help="Print the 8-chunk pilot plan and authorization status without network or writes")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=f"Isolated persistent output root (default: {DEFAULT_OUTPUT_DIR})")
    parser.add_argument("--o2-auth", default=None, help="Path to archived O-2 authorization JSON/MD/SHA-256 bundle")
    parser.add_argument("--o2-auth-id", default=None, help="Expected authorization_id inside O-2 bundle")
    parser.add_argument("--evidence-base-dir", default=None, help="Base directory resolving O-2 evidence_references relative paths")
    parser.add_argument(
        "--owner-storage-ref",
        default=None,
        help="Owner store authorization ref (OWNER-AUTH-YYYY-MM-DD-<id>), required whenever output-dir is outside TEMP",
    )
    parser.add_argument("--g6-ref", default=None, help="Approved G6 / A1 SIP entitlement probe confirmation reference")
    parser.add_argument("--g12-ref", default=None, help="Approved G12 bounded pilot launch sign-off reference")
    parser.add_argument("--feed", default=PILOT_FEED, help="Must be 'sip'")
    parser.add_argument("--timeframe", default="5Min", help="Must be '5Min' (or '5m')")
    parser.add_argument("--adjustment", default=PILOT_ADJUSTMENT, help="Must be 'raw'")
    parser.add_argument("--symbols", default="AAPL,ABBV,FB,LIN", help="Must match frozen pilot roster AAPL,ABBV,FB,LIN")
    parser.add_argument("--account-scope", default="default", help="Alpaca account rate-limiter scope label (default: default)")
    parser.add_argument("--max-rpm", type=int, default=PILOT_MAX_RPM, help=f"Internal account rate ceiling <= {PILOT_MAX_RPM} RPM")
    parser.add_argument("--budget", type=int, default=PILOT_MAX_REQUESTS, help=f"Hard HTTP request budget (worst-case min 60, max {PILOT_MAX_REQUESTS})")
    parser.add_argument("--max-mb", type=float, default=PILOT_MAX_MB,
                        help=f"Maximum pilot output directory size in MiB (<= {PILOT_MAX_MB})")
    parser.add_argument("--recheck", action="store_true", help="Re-fetch store chunks flagged recheck_required")

    args = parser.parse_args(argv)

    try:
        # 1. Strict parameter boundary checks (before touching disk or governance)
        if str(args.feed).strip().lower() != PILOT_FEED:
            raise RequestValidationError(f"Bounded pilot requires --feed sip (got {args.feed!r})")
        _normalize_cli_timeframe(args.timeframe)
        if str(args.adjustment).strip().lower() != PILOT_ADJUSTMENT:
            raise RequestValidationError(f"Bounded pilot requires --adjustment raw (got {args.adjustment!r})")
        req_syms = tuple(sorted(s.strip().upper() for s in str(args.symbols).split(",") if s.strip()))
        if req_syms != tuple(sorted(ROSTER_ROLES)):
            raise RequestValidationError(
                f"Bounded pilot roster is frozen at {sorted(ROSTER_ROLES)} (got {list(req_syms)}); expanding roster is forbidden"
            )
        if isinstance(args.max_rpm, bool) or not (1 <= int(args.max_rpm) <= PILOT_MAX_RPM):
            raise RequestValidationError(f"--max-rpm must be between 1 and {PILOT_MAX_RPM}")
        if isinstance(args.budget, bool) or not (1 <= int(args.budget) <= PILOT_MAX_REQUESTS):
            raise RequestValidationError(f"--budget must be between 1 and {PILOT_MAX_REQUESTS}")
        if not (0 < float(args.max_mb) <= PILOT_MAX_MB):
            raise RequestValidationError(f"--max-mb must be in (0, {PILOT_MAX_MB}]")
        max_bytes = int(float(args.max_mb) * 1024 * 1024)

        output_dir = validate_destination_root(Path(args.output_dir))
        plan = build_pilot_request_plan(budget=int(args.budget))
        o2_auth_path, evidence_base_dir = resolve_default_o2_paths(
            o2_auth_arg=args.o2_auth,
            evidence_base_arg=args.evidence_base_dir,
        )
        now = now_fn()
        gov = check_governance_gates(
            plan=plan,
            output_dir=output_dir,
            o2_auth_path=o2_auth_path,
            o2_expected_id=args.o2_auth_id,
            evidence_base_dir=evidence_base_dir,
            owner_storage_ref=args.owner_storage_ref,
            g6_ref=args.g6_ref,
            g12_ref=args.g12_ref,
            now_utc=now,
        )
        cred_report = dict(
            {"credential_override": "PRESENT"}
            if credential_override is not None
            else inspect_alpaca_credentials()
        )
        paper_err = _inspect_paper_key_status(cred_report, credential_override)
        if paper_err is not None:
            cred_report["paper_policy"] = paper_err

        # 2. Preflight & Dry-run modes: strictly read-only, zero network, zero disk writes
        if args.preflight or args.dry_run:
            mode_lbl = "PREFLIGHT" if args.preflight else "DRY-RUN"
            preflight_gov = gov
            if paper_err is not None:
                preflight_gov = GovernanceCheckResult(
                    o2_ok=gov.o2_ok,
                    o2_detail=gov.o2_detail,
                    o2_result=gov.o2_result,
                    owner_storage_ok=gov.owner_storage_ok,
                    owner_storage_detail=gov.owner_storage_detail,
                    owner_storage_ref=gov.owner_storage_ref,
                    g6_ok=gov.g6_ok,
                    g6_detail=gov.g6_detail,
                    g12_ok=gov.g12_ok,
                    g12_detail=gov.g12_detail,
                    missing_approvals=gov.missing_approvals + (f"PAPER_TRADING_KEY_REQUIRED ({paper_err})",),
                )
            text = _format_plan_and_governance_summary(
                mode=mode_lbl,
                plan=plan,
                output_dir=output_dir,
                gov=preflight_gov,
                cred_report=cred_report,
                max_rpm=int(args.max_rpm),
                max_bytes=max_bytes,
                o2_auth_path=o2_auth_path,
            )
            out.write(_sanitize_terminal_text(text) + "\n")
            out.flush()
            return 0

        # 3. Fail-closed authorization gate BEFORE any output directory creation or credential use
        if not gov.all_approved:
            msg = (
                "EXECUTION REFUSED (FAIL-CLOSED GOVERNANCE GATE): "
                + "; ".join(gov.missing_approvals)
            )
            err.write(_sanitize_terminal_text(msg) + "\n")
            err.flush()
            raise GovernanceBlockedError(msg)

        # Resolve & verify paper credentials before initializing persistent state
        cred = credential_override if credential_override is not None else resolve_alpaca_credential()
        _ensure_paper_trading_key_only(cred)

        # 4. Authorization approved -> now safe to initialize isolated storage, ledger, and shared rate limiter
        budget_dir = output_dir / "_pilot_budget"
        env_gate_raw = os.environ.get(DEFAULT_STATE_DIR_ENV, "").strip()
        gate_dir: Optional[Path] = (
            env_limiter_dir_override
            if env_limiter_dir_override is not None
            else (Path(env_gate_raw).expanduser() if env_gate_raw else None)
        )
        budget = open_plan_budget(plan, budget_dir, lock_clock=clock, sleeper=sleeper, wall_clock=wall_clock)
        gate_cfg = AccountLimitConfig(
            scope=f"alpaca:{args.account_scope}",
            owner_ceiling=int(args.max_rpm),
            owner_ref=f"Bounded pilot O2={gov.o2_result.authorization_id}; G6={args.g6_ref.strip()}; G12={args.g12_ref.strip()}",
        )
        gate = AlpacaAccountRateGate(gate_cfg, gate_dir, wall_clock=wall_clock, sleeper=sleeper, lock_clock=clock)
        registry = RateLimiterRegistry(clock=clock, sleeper=sleeper)
        try:
            shared_lim = SharedAlpacaRateLimiter(
                registry.limiter(alpaca_basic_budget(account_scope=args.account_scope)),
                wall_clock=wall_clock,
                account_gate=gate,
                request_budget=budget,
            )
            client = AlpacaDataClient(
                credential=cred,
                rate_limiter=shared_lim,
                transport=transport_override,
                max_retries=plan.max_retries,
                sleeper=sleeper,
            )
            cal = build_verified_us_equity_calendar(calendar_id=PILOT_CALENDAR_ID)
            hist = AlpacaHistoricalStocks(client=client, calendar=cal)
            max_cap = max(ch.page_cap for ch in plan.chunks)
            desc = alpaca_basic_descriptor(
                storage_confirmation_ref=gov.o2_result.authorization_id,
                o2_authorization_path=o2_auth_path,
                evidence_base_dir=evidence_base_dir,
                now_utc=now,
                storage_root=output_dir,
                feeds=(PILOT_FEED,),
                timeframes=(PILOT_TIMEFRAME,),
                entitlement_confirmation_ref=str(args.g6_ref).strip(),
            )
            adapter = AlpacaBarsAdapter(
                hist,
                descriptor=desc,
                now_fn=now_fn,
                require_asof=True,
                max_pages_per_request=max_cap,
            )
            identities = pilot_resolver()
            wiring_rec = verify_pilot_stack(
                plan,
                adapter,
                budget_dir,
                identities=identities,
                storage_root=output_dir,
                now_utc=now,
                evidence_base_dir=evidence_base_dir,
            )

            prog = _ForegroundProgress(
                out=out,
                plan=plan,
                budget=budget,
                gate=gate,
                client=client,
                output_dir=output_dir,
                clock=clock,
            )
            prog.log_header(
                f"[pilot][INIT] plan={plan.sha256[:16]} o2={gov.o2_result.authorization_id} "
                f"g6={str(args.g6_ref).strip()} g12={str(args.g12_ref).strip()} "
                f"output_dir={output_dir} budget={budget.consumed}/{budget.max_requests} "
                f"max_rpm={args.max_rpm} max_mb={args.max_mb}"
            )

            # Group symbol completions cleanly across the 2 windows -> 8 chunks
            sym_chunks_total: Dict[str, int] = {}
            sym_chunks_ok: Dict[str, int] = {}
            for ch in plan.chunks:
                sym_chunks_total[ch.symbol] = sym_chunks_total.get(ch.symbol, 0) + 1
                sym_chunks_ok[ch.symbol] = 0

            completed_symbols: set[str] = set()
            positive_failures: List[str] = []
            neg_ctrl_notes: List[str] = []
            chunk_summaries: List[Dict[str, Any]] = []
            base_run_id = plan_run_id(plan)

            for idx, ch in enumerate(plan.chunks, 1):
                cur_size = _dir_size_bytes(output_dir)
                if cur_size >= max_bytes:
                    raise DownloadSizeLimitError(
                        f"Pilot storage size {cur_size} bytes reached cap {max_bytes} bytes before {ch.chunk_id}"
                    )
                req = chunk_request(plan, ch.chunk_id, adapter)
                is_neg = ch.symbol in NEGATIVE_CONTROLS
                prog.on_chunk_start(idx=idx, chunk=ch, sym_done=len(completed_symbols))

                chunk_run_id = f"{base_run_id}.{ch.window.window_id}.{ch.symbol}"
                attempt_suffix = 1
                while (output_dir / "run_manifests" / f"{chunk_run_id}.json").exists():
                    chunk_run_id = f"{base_run_id}.{ch.window.window_id}.{ch.symbol}.r{attempt_suffix}"[:80]
                    attempt_suffix += 1

                req_before = budget.consumed
                retries_before = client.retry_count
                run = IngestionRun(
                    str(output_dir),
                    run_id=chunk_run_id,
                    provider=adapter,
                    registry=registry,
                    identities=identities,
                    calendar_id=PILOT_CALENDAR_ID,
                    code_version=PILOT_O2_CLI_VERSION,
                    now_fn=now_fn,
                    sleeper=sleeper,
                    owner_authorization_ref=gov.owner_storage_ref,
                    evidence_base_dir=str(evidence_base_dir) if evidence_base_dir is not None else None,
                    fetch_event_hook=prog.on_fetch_event,
                )
                manifest = run.execute(req, chunk=plan.chunk_span(ch), recheck=bool(args.recheck))
                ch_reports = manifest.get("chunks") or []
                rep0 = ch_reports[0] if ch_reports else {}
                ch_status = str(rep0.get("status") or manifest.get("status") or "UNKNOWN")
                bars_n = int(rep0.get("bars") or 0)
                req_delta = max(0, budget.consumed - req_before)
                retry_delta = max(0, client.retry_count - retries_before)
                failed_chunk = False
                if is_neg:
                    # LIN negative control: MUST commit 0 rows and remain unresolved
                    if ch_status == "FAILED_DQ":
                        sym_chunks_ok[ch.symbol] += 1
                        neg_ctrl_notes.append(f"{ch.chunk_id}:FAILED_DQ(bars_seen={bars_n},committed=0)")
                    elif ch_status in ("FAILED", "CONFLICT"):
                        failed_chunk = True
                        positive_failures.append(f"{ch.chunk_id}:{ch_status}")
                    else:
                        failed_chunk = True
                        positive_failures.append(f"{ch.chunk_id}:UNEXPECTED_NEGATIVE_CONTROL_COMMIT({ch_status})")
                else:
                    if ch_status in ("COMPLETE", "SKIPPED_ALREADY_COMPLETE", "REPAIRED_FROM_LEDGER"):
                        sym_chunks_ok[ch.symbol] += 1
                    else:
                        failed_chunk = True
                        positive_failures.append(f"{ch.chunk_id}:{ch_status}")

                pages_in_chunk = 0 if failed_chunk else max(0, req_delta - retry_delta)
                failed_in_chunk = max(1, req_delta) if failed_chunk else 0

                if sym_chunks_ok[ch.symbol] == sym_chunks_total[ch.symbol]:
                    completed_symbols.add(ch.symbol)

                prog.on_chunk_done(
                    symbol=ch.symbol,
                    status=ch_status,
                    bars_in_chunk=bars_n,
                    pages_in_chunk=pages_in_chunk,
                    failed_in_chunk=failed_in_chunk,
                    sym_done=len(completed_symbols),
                    negative_control=is_neg,
                )
                chunk_summaries.append({
                    "chunk_id": ch.chunk_id,
                    "symbol": ch.symbol,
                    "role": ROSTER_ROLES[ch.symbol],
                    "status": ch_status,
                    "bars_received": bars_n,
                    "manifest_status": manifest.get("status"),
                })
                post_chunk_bytes = _dir_size_bytes(output_dir)
                if post_chunk_bytes > max_bytes:
                    raise DownloadSizeLimitError(
                        f"Pilot storage size {post_chunk_bytes} bytes exceeded cap {max_bytes} bytes after {ch.chunk_id}"
                    )

            final_bytes = _dir_size_bytes(output_dir)
            if final_bytes > max_bytes:
                raise DownloadSizeLimitError(
                    f"Pilot storage size {final_bytes} bytes exceeded cap {max_bytes} bytes at completion"
                )
            exit_code = 1 if positive_failures else 0
            final_doc = {
                "execution_status": "COMPLETE" if exit_code == 0 else "FAILED",
                "exit_code": exit_code,
                "plan_sha256": plan.sha256,
                "wiring": wiring_rec,
                "symbols_completed": f"{len(completed_symbols)}/{prog.total_symbols}",
                "chunks_completed": f"{prog.chunks_done}/{prog.total_chunks}",
                "bars_received_total": prog.bars_received,
                "requests_consumed": budget.consumed,
                "request_budget_cap": budget.max_requests,
                "retries_total": client.retry_count,
                "failed_requests": prog.failed_requests,
                "storage_bytes": final_bytes,
                "negative_control_lin_notes": neg_ctrl_notes,
                "failures": positive_failures,
                "chunks": chunk_summaries,
            }
            out.write("[pilot][SUMMARY] " + _sanitize_terminal_text(json.dumps(final_doc, sort_keys=True)) + "\n")
            out.flush()
            return exit_code
        finally:
            registry.close()
    except KeyboardInterrupt:
        err.write("[pilot][INTERRUPTED] KeyboardInterrupt received; budget and durable checkpoints preserved.\n")
        err.flush()
        return 130
    except GovernanceBlockedError:
        return 2
    except Exception as exc:
        err.write(f"[pilot][ERROR] {type(exc).__name__}: {_sanitize_terminal_text(str(exc))}\n")
        err.flush()
        return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_pilot_o2_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
