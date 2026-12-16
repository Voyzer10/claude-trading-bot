"""Bulk US-equity downloader (Alpaca Basic, delayed SIP, raw) for own-account research: 2016-01-01 .. 2025-12-31.

    python -m ml_data.pipeline.bulk_us_cli universe  --root E:\\trading-bot\\us_equity_store ...
    python -m ml_data.pipeline.bulk_us_cli plan      --root ... --dataset daily --universe <csv>
    python -m ml_data.pipeline.bulk_us_cli daily     --root ... --universe <csv> --approve-plan <sha> ...
    python -m ml_data.pipeline.bulk_us_cli intraday  --root ... --symbols-file <txt> --approve-plan <sha> ...
    python -m ml_data.pipeline.bulk_us_cli status    --root ... [--verify]

Design (kept deliberately close to the bounded pilot's safety stack, scaled up instead of loosened):

* Same network path as the pilot: ``AlpacaDataClient`` (host/path allowlist, bounded retries) behind
  ``SharedAlpacaRateLimiter`` + ``AlpacaAccountRateGate`` (cross-process, <= 100 RPM) + ``PersistentRequestBudget``.
  The 150-request hard ceiling per budget ledger is kept: the run rolls to a fresh hash-chained ledger whenever the
  next chunk's worst case would not fit, so every HTTP attempt is still recorded in a tamper-evident ledger.
* Governance before any disk write or credential use: destination root rules (outside the repo, no ``data`` part, no
  holdout / archive / 2026+ tokens), O-2 storage authorization verified for exactly this interval, feed, adjustment,
  date range, storage formats and root, an owner storage ref, and ``--approve-plan`` equal to the plan's SHA-256.
* The sealed 2026+ holdout is never requested: windows are clamped to ``DEVELOPMENT_CUTOFF_UTC`` (2026-01-01T00:00Z).
* Storage per chunk: gzip raw page envelopes + one zstd parquet + a manifest written last (commit marker) holding
  SHA-256 and size of both files and the chunk's QA counts. A chunk without a manifest is not done and is fetched
  again on the next run; a chunk that overruns its page cap is never stored (fail closed per chunk).
* Universe from ``/v2/assets`` (active + inactive, ``us_equity``), filtered by exchange. Survivorship and ticker reuse
  are not solved here: inactive symbols are included, duplicates are flagged, and ``status`` reports symbols that came
  back empty, so gaps are visible rather than guessed.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, TextIO, Tuple
from zoneinfo import ZoneInfo

from ..calendars.verified_schedules import build_verified_us_equity_calendar
from ..ingestion.store import validate_owner_authorization_ref
from ..providers.account_rate_limit import (
    ACCOUNT_HARD_MAX_PER_MINUTE,
    DEFAULT_STATE_DIR_ENV,
    AccountLimitConfig,
    AlpacaAccountRateGate,
)
from ..providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ..providers.contracts import (
    HoldoutAccessError,
    LicenceError,
    ProviderPolicyError,
    RateLimitedError,
    RequestValidationError,
    canonical_sha256,
)
from ..providers.o2_authorization import verify_o2_authorization
from ..providers.policy import DEVELOPMENT_CUTOFF_UTC
from ..providers.rate_limit import RateLimiterRegistry
from ..providers.request_budget import (
    MAX_HTTP_REQUESTS,
    PersistentRequestBudget,
    RequestBudgetError,
)
from ..providers.request_plan import OBSERVED_MIN_BARS_PER_PAGE
from ..us import AlpacaCredential, AlpacaDataClient, inspect_alpaca_credentials, resolve_alpaca_credential
from ..us.exceptions import (
    AlpacaAdapterError,
    AlpacaAuthError,
    AlpacaInputError,
    AlpacaRateLimitError,
    AlpacaSubscriptionError,
)
from .pilot_o2_cli import validate_destination_root

UTC = timezone.utc
NY = ZoneInfo("America/New_York")

BULK_PLAN_VERSION = "alpaca-bulk-us-plan-1.0.0"
BULK_ENVELOPE_VERSION = "alpaca-bulk-raw-envelope-1.0.0"
BULK_MANIFEST_VERSION = "alpaca-bulk-chunk-manifest-1.0.0"
BULK_O2_AUTH_ID = "O2-AUTH-2026-12-15-ALPACA-BASIC-BULK-V3"
BULK_O2_REL_PATH = Path("local_market_data/authorizations/alpaca/O2_ALPACA_BULK_V3_AUTHORIZATION.json")
STORAGE_FORMATS = ("parquet", "json_raw_envelope")
FEED, ADJUSTMENT = "sip", "raw"
# raw = as traded (fills, backtests); all = split + dividend adjusted (returns, features, labels). Stored apart.
ADJUSTMENTS = ("raw", "all")
ADJUSTED_SUBDIR = {"raw": None, "all": "adjusted_all"}
CALENDAR_ID = "XNYS"
WINDOW_START_MIN = date(2016, 1, 1)
WINDOW_END_MAX = date(2025, 12, 31)

TIMEFRAMES: Dict[str, Dict[str, Any]] = {
    "1d": {"alpaca": "1Day", "dataset": "daily", "default_batch": 20},
    "5m": {"alpaca": "5Min", "dataset": "intraday", "default_batch": 4},
}
ALPACA_PAGE_LIMIT = 10_000
TYPICAL_BARS_PER_PAGE = 2_500          # owner pilot: Alpaca returned ~2.5k bars per page despite limit=10000
MAX_RETRIES = 2                        # attempts per page = 3, same as the pilot
ROUGH_BYTES_PER_BAR = 60               # gzip raw (~35 B) + zstd parquet (~25 B); a rough planning figure only
DEFAULT_EXCHANGES = ("NASDAQ", "NYSE")
MAX_CONSECUTIVE_FAILURES = 5


class BulkError(RuntimeError):
    pass


class PlanError(BulkError):
    pass


class GovernanceBlockedError(BulkError):
    pass


# --------------------------------------------------------------------------------------------------------- helpers

def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _atomic_write_json(path: Path, obj: Any) -> None:
    _atomic_write_bytes(path, (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ny_midnight_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=NY).astimezone(UTC)


def _parse_date(s: str, label: str) -> date:
    try:
        return date.fromisoformat(str(s).strip())
    except ValueError as exc:
        raise RequestValidationError(f"{label} must be YYYY-MM-DD (got {s!r})") from exc


def _window_utc(start: date, end: date) -> Tuple[datetime, datetime]:
    """Inclusive NY calendar dates -> [start_utc, end_utc), clamped to the sealed-holdout cutoff."""
    if start < WINDOW_START_MIN or end > WINDOW_END_MAX or end < start:
        raise HoldoutAccessError(
            f"window {start}..{end} must lie inside {WINDOW_START_MIN}..{WINDOW_END_MAX} (2026+ is the sealed holdout)")
    s = _ny_midnight_utc(start)
    e = min(_ny_midnight_utc(end + timedelta(days=1)), DEVELOPMENT_CUTOFF_UTC)
    return s, e


def _quarters(start: date, end: date) -> List[Tuple[date, date]]:
    out: List[Tuple[date, date]] = []
    q0 = date(start.year, 3 * ((start.month - 1) // 3) + 1, 1)
    while q0 <= end:
        nm = q0.month + 3
        q1 = date(q0.year + (nm > 12), (nm - 1) % 12 + 1, 1)
        out.append((max(q0, start), min(q1 - timedelta(days=1), end)))
        q0 = q1
    return out


# Exchange-style tickers only: AAPL, BRK.B, ABR.PRA, AAC.WS. Alpaca's inactive list also holds CUSIP-like ids of
# rights / CVRs / escrow lines (0029900E0, G2007L139, B042019) that /v2/stocks/bars rejects with HTTP 400.
SYMBOL_RE = re.compile(r"[A-Z]{1,6}(\.[A-Z]{1,5})?")
INVALID_SYMBOL_RE = re.compile(r"invalid symbol:\s*([A-Za-z0-9./-]+)")
MAX_EXCLUSIONS_PER_CHUNK = 10


def _normalize_symbol(raw: str) -> Optional[str]:
    s = str(raw or "").strip().upper()
    return s if SYMBOL_RE.fullmatch(s) else None


def read_symbols_file(path: Path) -> Tuple[str, ...]:
    syms: List[str] = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        t = line.split("#", 1)[0].strip()
        if not t:
            continue
        s = _normalize_symbol(t.split(",")[0])
        if s is None:
            raise RequestValidationError(f"unsupported symbol {t!r} in {path}")
        syms.append(s)
    if not syms:
        raise RequestValidationError(f"no symbols in {path}")
    return tuple(sorted(set(syms)))


def read_universe_csv(path: Path, *, exchanges: Sequence[str], only_status: str) -> Tuple[Tuple[str, ...], Dict[str, Any]]:
    want_ex = {e.strip().upper() for e in exchanges}
    syms: List[str] = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("exchange", "").upper() not in want_ex:
                continue
            if only_status != "all" and row.get("status", "").lower() != only_status:
                continue
            s = _normalize_symbol(row.get("symbol", ""))
            if s:
                syms.append(s)
    meta_path = Path(str(path)[: -len(".csv")] + ".manifest.json") if str(path).endswith(".csv") else None
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path and meta_path.exists() else {}
    if not syms:
        raise RequestValidationError(f"no symbols left in {path} after exchange/status filters")
    return tuple(sorted(set(syms))), meta


# ------------------------------------------------------------------------------------------------------------ plan

@dataclass(frozen=True)
class BulkChunk:
    chunk_id: str
    symbols: Tuple[str, ...]
    start_utc: datetime
    end_utc: datetime
    upper_bars: int
    page_cap: int

    @property
    def worst_case_requests(self) -> int:
        return self.page_cap * (MAX_RETRIES + 1)

    @property
    def expected_requests(self) -> int:
        return max(1, math.ceil(self.upper_bars / TYPICAL_BARS_PER_PAGE))

    def to_dict(self) -> Dict[str, Any]:
        return {"chunk_id": self.chunk_id, "symbols": list(self.symbols), "start_utc": _iso_z(self.start_utc),
                "end_utc": _iso_z(self.end_utc), "upper_bars": self.upper_bars, "page_cap": self.page_cap}


@dataclass(frozen=True)
class BulkPlan:
    timeframe: str
    start: date
    end: date
    asof: str
    symbols: Tuple[str, ...]
    batch_size: int
    chunks: Tuple[BulkChunk, ...]
    source: Dict[str, Any] = field(default_factory=dict)
    adjustment: str = ADJUSTMENT

    @property
    def dataset(self) -> str:
        return TIMEFRAMES[self.timeframe]["dataset"]

    def header(self) -> Dict[str, Any]:
        return {"version": BULK_PLAN_VERSION, "timeframe": self.timeframe, "feed": FEED, "adjustment": self.adjustment,
                "start": self.start.isoformat(), "end": self.end.isoformat(), "asof": self.asof,
                "batch_size": self.batch_size, "symbols_sha256": canonical_sha256(list(self.symbols)),
                "n_symbols": len(self.symbols), "observed_min_bars_per_page": OBSERVED_MIN_BARS_PER_PAGE,
                "max_retries": MAX_RETRIES, "source": self.source}

    @property
    def sha256(self) -> str:
        return canonical_sha256({"header": self.header(), "chunks": [c.to_dict() for c in self.chunks]})

    @property
    def expected_requests(self) -> int:
        return sum(c.expected_requests for c in self.chunks)

    @property
    def worst_case_requests(self) -> int:
        return sum(c.worst_case_requests for c in self.chunks)

    @property
    def upper_bars(self) -> int:
        return sum(c.upper_bars for c in self.chunks)

    def to_dict(self) -> Dict[str, Any]:
        return {"plan_sha256": self.sha256, "header": self.header(), "chunks": [c.to_dict() for c in self.chunks]}


def _bars_upper(calendar: Any, timeframe: str, s: datetime, e: datetime) -> int:
    """Upper bound of bars per symbol in [s, e): trading days for 1d, extended-hours 5m slots for 5m."""
    d, last, n = s.astimezone(NY).date(), (e - timedelta(seconds=1)).astimezone(NY).date(), 0
    step = timedelta(minutes=5)
    while d <= last:
        if calendar.is_trading_day(d, require_verified=True):
            if timeframe == "1d":
                n += 1
            else:
                x = calendar.extended_hours_bounds(d, require_verified=True)
                lo, hi = max(x[0].astimezone(UTC), s), min(x[3].astimezone(UTC), e)
                if hi > lo:
                    n += int((hi - lo) // step)
        d += timedelta(days=1)
    return n


def build_bulk_plan(symbols: Sequence[str], *, timeframe: str, start: date, end: date, asof: str,
                    batch_size: Optional[int] = None, calendar: Any = None,
                    source: Optional[Dict[str, Any]] = None, adjustment: str = ADJUSTMENT) -> BulkPlan:
    if adjustment not in ADJUSTMENTS:
        raise PlanError(f"adjustment must be one of {ADJUSTMENTS}")
    if timeframe not in TIMEFRAMES:
        raise PlanError(f"timeframe must be one of {sorted(TIMEFRAMES)}")
    syms = tuple(sorted({s for s in (_normalize_symbol(x) for x in symbols) if s}))
    if not syms:
        raise PlanError("no symbols")
    if asof != "-":
        a = _parse_date(asof, "--asof")
        if a >= DEVELOPMENT_CUTOFF_UTC.date() + timedelta(days=36500) or a < WINDOW_START_MIN:
            raise PlanError("--asof out of range")
    bs = int(batch_size or TIMEFRAMES[timeframe]["default_batch"])
    if not (1 <= bs <= 100):
        raise PlanError("--batch-size must be 1..100")
    cal = calendar or build_verified_us_equity_calendar(calendar_id=CALENDAR_ID)
    windows = [(start, end)] if timeframe == "1d" else _quarters(start, end)
    chunks: List[BulkChunk] = []
    for ws, we in windows:
        s_utc, e_utc = _window_utc(ws, we)
        per_sym = _bars_upper(cal, timeframe, s_utc, e_utc)
        if per_sym == 0:
            continue
        for i in range(0, len(syms), bs):
            batch = syms[i:i + bs]
            upper = per_sym * len(batch)
            cap = max(1, math.ceil(upper / OBSERVED_MIN_BARS_PER_PAGE)) + 1
            if cap * (MAX_RETRIES + 1) > MAX_HTTP_REQUESTS:
                raise PlanError(
                    f"a {timeframe} chunk of {len(batch)} symbols needs up to {cap} pages ({cap * (MAX_RETRIES + 1)} "
                    f"attempts) > the {MAX_HTTP_REQUESTS}-request ledger ceiling; use a smaller --batch-size")
            cid = f"{timeframe}_{ws.isoformat()}_{canonical_sha256([timeframe, list(batch), _iso_z(s_utc), _iso_z(e_utc), asof])[:12]}"
            chunks.append(BulkChunk(cid, batch, s_utc, e_utc, upper, cap))
    if not chunks:
        raise PlanError("the window has no trading sessions")
    return BulkPlan(timeframe, start, end, asof, syms, bs, tuple(chunks), dict(source or {}), adjustment)


# ---------------------------------------------------------------------------------------------------------- layout

class StoreLayout:
    """Raw-adjusted data lives directly under the store root (as first downloaded); adjusted data in a subfolder."""

    def __init__(self, root: Path, adjustment: str = ADJUSTMENT) -> None:
        if adjustment not in ADJUSTMENTS:
            raise PlanError(f"adjustment must be one of {ADJUSTMENTS}")
        self.top = root
        sub = ADJUSTED_SUBDIR[adjustment]
        self.root = root / sub if sub else root

    def raw(self, tf: str, c: BulkChunk) -> Path:
        return self.root / "raw" / tf / c.start_utc.astimezone(NY).strftime("%Y") / f"{c.chunk_id}.json.gz"

    def parquet(self, tf: str, c: BulkChunk) -> Path:
        return self.root / "bars" / tf / f"year={c.start_utc.astimezone(NY).year}" / f"{c.chunk_id}.parquet"

    def manifest(self, tf: str, c: BulkChunk) -> Path:
        return self.root / "manifests" / tf / f"{c.chunk_id}.json"

    def failure(self, tf: str, c: BulkChunk) -> Path:
        return self.root / "failures" / tf / f"{c.chunk_id}.json"

    def plan_file(self, plan: BulkPlan) -> Path:
        return self.root / "plans" / f"{plan.timeframe}_{plan.sha256[:16]}.json"

    def budget_dir(self) -> Path:
        return self.root / "_bulk_budget"

    def universe_dir(self) -> Path:
        return self.top / "universe"


def chunk_is_complete(layout: StoreLayout, tf: str, c: BulkChunk, *, verify_hashes: bool = False) -> bool:
    mp = layout.manifest(tf, c)
    if not mp.exists():
        return False
    try:
        m = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if m.get("version") != BULK_MANIFEST_VERSION or m.get("chunk_id") != c.chunk_id:
        return False
    for key in ("raw", "parquet"):
        f = m.get("files", {}).get(key) or {}
        p = layout.root / f.get("path", "")
        if not f.get("path") or not p.is_file() or p.stat().st_size != f.get("bytes"):
            return False
        if verify_hashes and _sha256_file(p) != f.get("sha256"):
            return False
    return True


# --------------------------------------------------------------------------------------------------------- budget

class RollingBudget:
    """Hash-chained ``PersistentRequestBudget`` ledgers of <= 150 attempts each, rolled per chunk worst case."""

    def __init__(self, ledger_dir: Path, run_prefix: str, *, wall_clock: Callable[[], float],
                 lock_clock: Callable[[], float], sleeper: Callable[[float], None]) -> None:
        self.dir, self.prefix = ledger_dir, run_prefix
        self._kw = dict(wall_clock=wall_clock, lock_clock=lock_clock, sleeper=sleeper)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.current: Optional[PersistentRequestBudget] = None
        self.index = 0
        self.consumed_before_this_run = 0
        existing = sorted(self.dir.glob(f"{self.prefix}_*.json"))
        for p in existing:
            b = PersistentRequestBudget(p, run_id=p.stem, max_requests=MAX_HTTP_REQUESTS, mode="resume", **self._kw)
            self.consumed_before_this_run += int(b.state()["consumed"])
            self.current, self.index = b, int(p.stem.rsplit("_", 1)[1])
        self._consumed_at_open = self._ledger_consumed()

    def _ledger_consumed(self) -> int:
        return int(self.current.state()["consumed"]) if self.current is not None else 0

    def remaining(self) -> int:
        return MAX_HTTP_REQUESTS - self._ledger_consumed() if self.current is not None else 0

    def ensure(self, worst_case: int) -> PersistentRequestBudget:
        if worst_case > MAX_HTTP_REQUESTS:
            raise RequestBudgetError(f"chunk worst case {worst_case} exceeds the {MAX_HTTP_REQUESTS} ledger ceiling")
        if self.current is None or self.remaining() < worst_case:
            self._closed_this_run = getattr(self, "_closed_this_run", 0) + (
                self._ledger_consumed() - self._consumed_at_open if self.current is not None else 0)
            self.index += 1
            p = self.dir / f"{self.prefix}_{self.index:05d}.json"
            self.current = PersistentRequestBudget(p, run_id=p.stem, max_requests=MAX_HTTP_REQUESTS, mode="create",
                                                   **self._kw)
            self._consumed_at_open = 0
        return self.current

    def consumed_this_run(self) -> int:
        return getattr(self, "_closed_this_run", 0) + self._ledger_consumed() - self._consumed_at_open


# ------------------------------------------------------------------------------------------------------- governance

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_o2_path(arg: Optional[str], evidence_base: Optional[str] = None) -> Tuple[Path, Optional[Path]]:
    p = Path(arg).expanduser() if arg else _repo_root() / BULK_O2_REL_PATH
    p = p.absolute()
    if evidence_base:
        return p, Path(evidence_base).expanduser().resolve()
    return p, next((a.parent for a in p.parents if a.name == "local_market_data"), None)


def check_governance(*, root: Path, o2_path: Path, o2_base: Optional[Path], o2_id: str, owner_storage_ref: Optional[str],
                     timeframes: Sequence[str], adjustments: Sequence[str] = (ADJUSTMENT,), start_utc: Optional[datetime], end_utc: Optional[datetime],
                     now_utc: datetime) -> Tuple[List[str], Optional[Any]]:
    problems: List[str] = []
    o2 = None
    try:
        o2 = verify_o2_authorization(
            o2_path, now_utc=now_utc, expected_authorization_id=o2_id, base_dir=o2_base,
            requested_feeds=(FEED,), requested_intervals=tuple(timeframes), requested_adjustments=tuple(adjustments),
            request_start_utc=start_utc, request_end_utc=end_utc, requested_storage_formats=STORAGE_FORMATS,
            requested_storage_root=root)
    except (LicenceError, HoldoutAccessError, ProviderPolicyError) as exc:
        problems.append(f"O-2: {exc}")
    try:
        if validate_owner_authorization_ref(owner_storage_ref) is None:
            problems.append("owner storage ref missing (--owner-storage-ref OWNER-AUTH-YYYY-MM-DD-...)")
    except ProviderPolicyError as exc:
        problems.append(f"owner storage ref: {exc}")
    return problems, o2


# ----------------------------------------------------------------------------------------------------------- fetch

@dataclass
class ChunkOutcome:
    status: str                 # COMPLETE | SKIPPED | FAILED | INCOMPLETE
    requests: int = 0
    bars: int = 0
    error: Optional[str] = None


def _fetch_pages(client: AlpacaDataClient, tf: str, c: BulkChunk, asof: str, adjustment: str = ADJUSTMENT) -> Tuple[List[Dict[str, Any]], bool, Dict[str, Any]]:
    params: Dict[str, Any] = {"symbols": ",".join(c.symbols), "timeframe": TIMEFRAMES[tf]["alpaca"],
                              "start": _iso_z(c.start_utc), "end": _iso_z(c.end_utc), "limit": ALPACA_PAGE_LIMIT,
                              "feed": FEED, "adjustment": adjustment, "sort": "asc", "asof": asof}
    base = dict(params)
    pages: List[Dict[str, Any]] = []
    seen: set = set()
    token: Optional[str] = None
    for _ in range(c.page_cap):
        if token:
            params["page_token"] = token
        resp = client.request("data", "/v2/stocks/bars", params=dict(params))
        body = resp.body if isinstance(resp.body, dict) else {}
        if not isinstance(resp.body, dict):
            raise AlpacaAdapterError("/v2/stocks/bars body must be an object")
        pages.append(body)
        nxt = body.get("next_page_token")
        token = str(nxt) if nxt else None
        if token is None:
            return pages, True, base
        if token in seen:
            raise AlpacaAdapterError(f"repeated next_page_token after {len(pages)} pages")
        seen.add(token)
    return pages, False, base


def _fetch_with_exclusions(client: AlpacaDataClient, tf: str, c: BulkChunk, asof: str,
                           before_attempt: Callable[[], None], adjustment: str = ADJUSTMENT) -> Tuple[List[Dict[str, Any]], bool, Dict[str, Any], List[str]]:
    """Fetch a chunk; when Alpaca rejects one symbol (HTTP 400 'invalid symbol: X'), drop X, record it, retry."""
    from dataclasses import replace
    syms, excluded = list(c.symbols), []
    while True:
        before_attempt()
        try:
            pages, complete, base = _fetch_pages(client, tf, replace(c, symbols=tuple(syms)), asof, adjustment)
            return pages, complete, base, excluded
        except AlpacaInputError as exc:
            m = INVALID_SYMBOL_RE.search(str(exc))
            bad = m.group(1).upper() if m else None
            if bad not in syms or len(excluded) >= MAX_EXCLUSIONS_PER_CHUNK:
                raise
            syms.remove(bad)
            excluded.append(bad)
            if not syms:
                return [], True, {}, excluded


def _session_tag(calendar: Any, ts_utc: datetime, cache: Dict[date, Any]) -> str:
    d = ts_utc.astimezone(NY).date()
    if d not in cache:
        if calendar.is_trading_day(d, require_verified=True):
            o, c = calendar.session_bounds(d, require_verified=True)
            cache[d] = (o.astimezone(UTC), c.astimezone(UTC))
        else:
            cache[d] = None
    b = cache[d]
    if b is None:
        return "closed"
    return "pre" if ts_utc < b[0] else ("regular" if ts_utc < b[1] else "post")


def parse_pages(pages: Sequence[Mapping[str, Any]], c: BulkChunk, tf: str, calendar: Any) -> Tuple[Dict[str, list], Dict[str, Any]]:
    cols: Dict[str, list] = {k: [] for k in ("symbol", "ts_utc", "open", "high", "low", "close", "volume",
                                            "trade_count", "vwap", "session")}
    seen: set = set()
    qa = {"duplicates_dropped": 0, "out_of_range_dropped": 0, "invalid_dropped": 0, "unexpected_symbol_bars": 0,
          "non_trading_day_bars": 0, "invalid_samples": [], "bars_by_symbol": {s: 0 for s in c.symbols},
          "session_counts": {}}
    want = set(c.symbols)
    cache: Dict[date, Any] = {}
    for page in pages:
        bars = page.get("bars") or {}
        if not isinstance(bars, dict):
            continue
        for sym, rows in bars.items():
            s = str(sym).upper()
            if s not in want:
                qa["unexpected_symbol_bars"] += len(rows or ())
                continue
            for b in rows or ():
                try:
                    ts = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(UTC)
                    o, h, l, cl = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
                    v = int(b["v"])
                except (KeyError, TypeError, ValueError):
                    qa["invalid_dropped"] += 1
                    continue
                if ts < c.start_utc or ts >= c.end_utc:
                    qa["out_of_range_dropped"] += 1
                    continue
                if (s, ts) in seen:
                    qa["duplicates_dropped"] += 1
                    continue
                if not all(math.isfinite(x) and x > 0 for x in (o, h, l, cl)) or h < max(o, cl) or l > min(o, cl) or v < 0:
                    qa["invalid_dropped"] += 1
                    if len(qa["invalid_samples"]) < 5:
                        qa["invalid_samples"].append({"symbol": s, "t": _iso_z(ts), "o": o, "h": h, "l": l, "c": cl, "v": v})
                    continue
                seen.add((s, ts))
                sess = "day" if tf == "1d" else _session_tag(calendar, ts, cache)
                if tf == "1d" and not calendar.is_trading_day(ts.astimezone(NY).date(), require_verified=True):
                    qa["non_trading_day_bars"] += 1
                if sess == "closed":
                    qa["non_trading_day_bars"] += 1
                qa["session_counts"][sess] = qa["session_counts"].get(sess, 0) + 1
                qa["bars_by_symbol"][s] += 1
                for k, val in (("symbol", s), ("ts_utc", ts), ("open", o), ("high", h), ("low", l), ("close", cl),
                               ("volume", v), ("trade_count", int(b["n"]) if b.get("n") is not None else None),
                               ("vwap", float(b["vw"]) if b.get("vw") is not None else None), ("session", sess)):
                    cols[k].append(val)
    qa["symbols_without_bars"] = sorted(s for s, n in qa["bars_by_symbol"].items() if n == 0)
    return cols, qa


def _parquet_bytes(cols: Dict[str, list]) -> bytes:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise BulkError("pyarrow is required (pip install -r ml_data/requirements.txt)") from exc
    schema = pa.schema([("symbol", pa.string()), ("ts_utc", pa.timestamp("us", tz="UTC")), ("open", pa.float64()),
                        ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
                        ("volume", pa.int64()), ("trade_count", pa.int64()), ("vwap", pa.float64()),
                        ("session", pa.string())])
    table = pa.Table.from_pydict(cols, schema=schema)
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="zstd")
    return buf.getvalue()


def store_chunk(layout: StoreLayout, plan: BulkPlan, c: BulkChunk, pages: List[Dict[str, Any]], base_params: Dict[str, Any],
                calendar: Any, requests_used: int, now_utc: datetime, excluded: Sequence[str] = ()) -> int:
    tf = plan.timeframe
    cols, qa = parse_pages(pages, c, tf, calendar)
    qa["invalid_symbols_excluded"] = list(excluded)
    envelope = {"version": BULK_ENVELOPE_VERSION, "provider": "alpaca", "endpoint": "/v2/stocks/bars",
                "request": base_params, "chunk": c.to_dict(), "plan_sha256": plan.sha256,
                "fetched_utc": _iso_z(now_utc), "pages": pages}
    raw_bytes = gzip.compress(json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8"), 6)
    pq_bytes = _parquet_bytes(cols)
    rp, pp = layout.raw(tf, c), layout.parquet(tf, c)
    _atomic_write_bytes(rp, raw_bytes)
    _atomic_write_bytes(pp, pq_bytes)
    manifest = {
        "version": BULK_MANIFEST_VERSION, "chunk_id": c.chunk_id, "plan_sha256": plan.sha256, "timeframe": tf,
        "feed": FEED, "adjustment": plan.adjustment, "asof": plan.asof, "chunk": c.to_dict(),
        "completed_utc": _iso_z(now_utc), "pages": len(pages), "http_attempts_upper": requests_used,
        "rows": len(cols["symbol"]),
        "files": {"raw": {"path": rp.relative_to(layout.root).as_posix(), "bytes": len(raw_bytes),
                          "sha256": hashlib.sha256(raw_bytes).hexdigest()},
                  "parquet": {"path": pp.relative_to(layout.root).as_posix(), "bytes": len(pq_bytes),
                              "sha256": hashlib.sha256(pq_bytes).hexdigest()}},
        "qa": qa,
    }
    _atomic_write_json(layout.manifest(tf, c), manifest)          # commit marker, written last
    fp = layout.failure(tf, c)
    if fp.exists():
        fp.unlink()
    return len(cols["symbol"])


# -------------------------------------------------------------------------------------------------------- runtime

@dataclass
class Runtime:
    client: AlpacaDataClient
    limiter: SharedAlpacaRateLimiter
    budget: RollingBudget


def build_runtime(*, root: Path, budget_dir: Path, run_prefix: str, max_rpm: int, account_scope: str, cred: AlpacaCredential,
                  owner_ref: str, clock: Callable[[], float], wall_clock: Callable[[], float],
                  sleeper: Callable[[float], None], transport: Optional[Any], gate_dir: Optional[Path]) -> Runtime:
    budget = RollingBudget(budget_dir, run_prefix, wall_clock=wall_clock, lock_clock=clock, sleeper=sleeper)
    first = budget.ensure(1)
    gate = AlpacaAccountRateGate(
        AccountLimitConfig(scope=f"alpaca:{account_scope}", owner_ceiling=int(max_rpm), owner_ref=owner_ref),
        gate_dir, wall_clock=wall_clock, sleeper=sleeper, lock_clock=clock)
    registry = RateLimiterRegistry(clock=clock, sleeper=sleeper)
    lim = SharedAlpacaRateLimiter(registry.limiter(alpaca_basic_budget(account_scope=account_scope)),
                                  wall_clock=wall_clock, account_gate=gate, request_budget=first)
    client = AlpacaDataClient(credential=cred, rate_limiter=lim, transport=transport, max_retries=MAX_RETRIES,
                              sleeper=sleeper)
    return Runtime(client, lim, budget)


def run_plan(plan: BulkPlan, layout: StoreLayout, rt: Runtime, *, out: TextIO, now_fn: Callable[[], datetime],
             max_requests: Optional[int], max_chunks: Optional[int], min_free_gb: float,
             calendar: Any) -> Dict[str, Any]:
    tf = plan.timeframe
    summary = {"complete": 0, "skipped": 0, "failed": 0, "incomplete": 0, "bars": 0, "stopped": None}
    consecutive_fail = 0
    done_now = 0
    t0 = time.monotonic()
    pending = [c for c in plan.chunks if not chunk_is_complete(layout, tf, c)]
    summary["skipped"] = len(plan.chunks) - len(pending)
    out.write(f"[bulk] {tf}: {len(plan.chunks)} chunks, {summary['skipped']} already complete, {len(pending)} to fetch\n")
    out.flush()
    for i, c in enumerate(pending, 1):
        if max_chunks is not None and done_now >= max_chunks:
            summary["stopped"] = f"--max-chunks {max_chunks} reached"
            break
        if max_requests is not None and rt.budget.consumed_this_run() + c.worst_case_requests > max_requests:
            summary["stopped"] = f"--max-requests {max_requests} would be exceeded by the next chunk"
            break
        free_gb = shutil.disk_usage(layout.root).free / 1e9
        if free_gb < min_free_gb:
            summary["stopped"] = f"free disk {free_gb:.1f} GB < --min-free-gb {min_free_gb}"
            break
        before = rt.budget.consumed_this_run()

        def _budget_for_attempt(c=c) -> None:
            rt.limiter.request_budget = rt.budget.ensure(c.worst_case_requests)

        try:
            pages, complete, base, excluded = _fetch_with_exclusions(rt.client, tf, c, plan.asof, _budget_for_attempt,
                                                                     plan.adjustment)
        except (RateLimitedError, AlpacaRateLimitError, AlpacaAuthError, AlpacaSubscriptionError, RequestBudgetError) as exc:
            _atomic_write_json(layout.failure(tf, c), {"chunk": c.to_dict(), "error": type(exc).__name__,
                                                       "detail": str(exc)[:500], "utc": _iso_z(now_fn())})
            summary["failed"] += 1
            summary["stopped"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            break
        except (AlpacaInputError, AlpacaAdapterError) as exc:
            _atomic_write_json(layout.failure(tf, c), {"chunk": c.to_dict(), "error": type(exc).__name__,
                                                       "detail": str(exc)[:500], "utc": _iso_z(now_fn())})
            summary["failed"] += 1
            consecutive_fail += 1
            out.write(f"[bulk] FAILED {c.chunk_id}: {type(exc).__name__}: {str(exc)[:160]}\n")
            if consecutive_fail >= MAX_CONSECUTIVE_FAILURES:
                summary["stopped"] = f"{MAX_CONSECUTIVE_FAILURES} consecutive chunk failures"
                break
            continue
        used = rt.budget.consumed_this_run() - before
        if not complete:
            _atomic_write_json(layout.failure(tf, c), {"chunk": c.to_dict(), "error": "PAGINATION_INCOMPLETE",
                                                       "detail": f"page cap {c.page_cap} reached; nothing stored",
                                                       "utc": _iso_z(now_fn())})
            summary["incomplete"] += 1
            out.write(f"[bulk] INCOMPLETE {c.chunk_id}: page cap {c.page_cap} reached, not stored\n")
            continue
        if excluded:
            out.write(f"[bulk] {c.chunk_id}: excluded invalid symbols {excluded}\n")
        rows = store_chunk(layout, plan, c, pages, base, calendar, used, now_fn(), excluded=excluded)
        consecutive_fail = 0
        done_now += 1
        summary["complete"] += 1
        summary["bars"] += rows
        if i == 1 or i % 10 == 0 or i == len(pending):
            el = time.monotonic() - t0
            rate = rt.budget.consumed_this_run() / max(el / 60.0, 1e-9)
            out.write(f"[bulk] {i}/{len(pending)} chunks | {summary['bars']:,} bars | "
                      f"{rt.budget.consumed_this_run()} requests this run | {rate:.0f} req/min\n")
            out.flush()
    summary["requests_this_run"] = rt.budget.consumed_this_run()
    return summary


# ------------------------------------------------------------------------------------------------------- universe

def fetch_universe(client: AlpacaDataClient, *, exchanges: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    raw: Dict[str, Any] = {}
    rows: List[Dict[str, Any]] = []
    want_ex = {e.upper() for e in exchanges}
    for status in ("active", "inactive"):
        resp = client.request("trading", "/v2/assets", params={"status": status, "asset_class": "us_equity"})
        if not isinstance(resp.body, list):
            raise AlpacaAdapterError("/v2/assets body must be a list")
        raw[status] = resp.body
        for a in resp.body:
            ex = str(a.get("exchange") or "").upper()
            sym = _normalize_symbol(a.get("symbol"))
            if ex not in want_ex or sym is None:
                continue
            name = str(a.get("name") or "")
            rows.append({"symbol": sym, "name": name, "exchange": ex, "status": status,
                         "class": str(a.get("class") or ""), "tradable": bool(a.get("tradable")),
                         "asset_id": str(a.get("id") or ""),
                         "etf_hint": any(t in name.upper() for t in (" ETF", "ETF ", " FUND", " TRUST", "ISHARES", "SPDR"))})
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["symbol"]] = counts.get(r["symbol"], 0) + 1
    for r in rows:
        r["symbol_dup"] = counts[r["symbol"]] > 1
    rows.sort(key=lambda r: (r["symbol"], r["status"], r["asset_id"]))
    return rows, raw


# ------------------------------------------------------------------------------------------------------------ status

def store_status(root: Path, *, verify: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {"root": str(root), "timeframes": {}}
    for adj in ADJUSTMENTS:
        _status_one(StoreLayout(root, adj), adj, verify, out)
    try:
        out["free_gb"] = round(shutil.disk_usage(root).free / 1e9, 1)
    except OSError:
        out["free_gb"] = None
    return out


def _status_one(layout: "StoreLayout", adj: str, verify: bool, out: Dict[str, Any]) -> None:
    root = layout.root
    for tf in TIMEFRAMES:
        plans = sorted((root / "plans").glob(f"{tf}_*.json"), key=lambda p: p.stat().st_mtime) if (root / "plans").exists() else []
        if not plans:
            continue
        plan_doc = json.loads(plans[-1].read_text(encoding="utf-8"))
        st = {"plan_file": plans[-1].name, "plan_sha256": plan_doc["plan_sha256"], "chunks": len(plan_doc["chunks"]),
              "complete": 0, "failed": 0, "pending": 0, "rows": 0, "bytes": 0, "invalid_dropped": 0,
              "duplicates_dropped": 0, "non_trading_day_bars": 0, "session_counts": {},
              "symbols_with_bars": set(), "symbols_planned": set(), "hash_mismatch": 0, "failures": {},
              "invalid_symbols_excluded": []}
        for cd in plan_doc["chunks"]:
            c = BulkChunk(cd["chunk_id"], tuple(cd["symbols"]),
                          datetime.fromisoformat(cd["start_utc"].replace("Z", "+00:00")),
                          datetime.fromisoformat(cd["end_utc"].replace("Z", "+00:00")), cd["upper_bars"], cd["page_cap"])
            st["symbols_planned"].update(c.symbols)
            if chunk_is_complete(layout, tf, c):
                if verify and not chunk_is_complete(layout, tf, c, verify_hashes=True):
                    st["hash_mismatch"] += 1
                m = json.loads(layout.manifest(tf, c).read_text(encoding="utf-8"))
                st["complete"] += 1
                st["rows"] += m["rows"]
                st["bytes"] += m["files"]["raw"]["bytes"] + m["files"]["parquet"]["bytes"]
                q = m["qa"]
                for k in ("invalid_dropped", "duplicates_dropped", "non_trading_day_bars"):
                    st[k] += q.get(k, 0)
                for k, v in q.get("session_counts", {}).items():
                    st["session_counts"][k] = st["session_counts"].get(k, 0) + v
                st["symbols_with_bars"].update(s for s, n in q["bars_by_symbol"].items() if n)
                st["invalid_symbols_excluded"].extend(q.get("invalid_symbols_excluded", []))
            elif layout.failure(tf, c).exists():
                st["failed"] += 1
                err = json.loads(layout.failure(tf, c).read_text(encoding="utf-8")).get("error", "?")
                st["failures"][err] = st["failures"].get(err, 0) + 1
            else:
                st["pending"] += 1
        st["symbols_planned_n"] = len(st["symbols_planned"])
        st["symbols_with_bars_n"] = len(st["symbols_with_bars"])
        del st["symbols_planned"], st["symbols_with_bars"]
        st["adjustment"] = adj
        out["timeframes"][tf if adj == ADJUSTMENT else f"{tf}@{adj}"] = st


# --------------------------------------------------------------------------------------------------------------- CLI

def _plan_text(plan: BulkPlan, root: Path, max_rpm: int) -> str:
    gb = plan.upper_bars * ROUGH_BYTES_PER_BAR / 1e9
    hrs = plan.expected_requests / max(max_rpm, 1) / 60.0
    try:
        free = f"{shutil.disk_usage(root if root.exists() else root.anchor).free / 1e9:.0f} GB"
    except OSError:
        free = "unknown"
    lines = [
        f"BULK PLAN ({plan.dataset}, {plan.timeframe}, feed={FEED}, adjustment={plan.adjustment}, asof={plan.asof})",
        f"  window      : {plan.start} .. {plan.end} (2026+ holdout sealed; end clamped to {_iso_z(DEVELOPMENT_CUTOFF_UTC)})",
        f"  symbols     : {len(plan.symbols):,}   batch size {plan.batch_size}   chunks {len(plan.chunks):,}",
        f"  requests    : ~{plan.expected_requests:,} expected (upper bound at ~{TYPICAL_BARS_PER_PAGE:,} bars/page), "
        f"worst case {plan.worst_case_requests:,}",
        f"  time        : ~{hrs:.1f} h at {max_rpm} RPM (less if many symbols have short histories)",
        f"  disk        : <= ~{gb:.1f} GB rough upper bound (raw gzip + zstd parquet); free at destination: {free}",
        f"  root        : {root}",
        f"  plan sha256 : {plan.sha256}",
        "  To run, pass --approve-plan with the sha256 above (any input change gives a new sha).",
    ]
    return "\n".join(lines)


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", required=True, help="store root, e.g. E:\\trading-bot\\us_equity_store")


def _gov_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--o2-auth", default=None, help="O-2 bulk record (.json); default: repo " + BULK_O2_REL_PATH.as_posix())
    p.add_argument("--o2-auth-id", default=BULK_O2_AUTH_ID)
    p.add_argument("--evidence-base-dir", default=None, help="base for O-2 evidence paths (default: parent of local_market_data)")
    p.add_argument("--owner-storage-ref", default=None)
    p.add_argument("--max-rpm", type=int, default=ACCOUNT_HARD_MAX_PER_MINUTE)
    p.add_argument("--account-scope", default="default")


def _plan_args(p: argparse.ArgumentParser, *, dataset: Optional[str]) -> None:
    if dataset is None:
        p.add_argument("--dataset", choices=("daily", "intraday"), required=True)
    p.add_argument("--universe", default=None, help="universe CSV written by the 'universe' command")
    p.add_argument("--symbols-file", default=None, help="one symbol per line (overrides --universe)")
    p.add_argument("--exchanges", default=",".join(DEFAULT_EXCHANGES))
    p.add_argument("--only-status", choices=("all", "active", "inactive"), default="all")
    p.add_argument("--start", default=WINDOW_START_MIN.isoformat())
    p.add_argument("--end", default=WINDOW_END_MAX.isoformat())
    p.add_argument("--asof", default=None, help="Alpaca symbol-mapping date YYYY-MM-DD or '-' (default: universe snapshot date)")
    p.add_argument("--batch-size", type=int, default=None)
    p.add_argument("--adjustment", choices=ADJUSTMENTS, default=ADJUSTMENT,
                   help="raw = as traded; all = split+dividend adjusted (stored under <root>/adjusted_all)")


def _resolve_plan(args: argparse.Namespace, dataset: str) -> BulkPlan:
    tf = "1d" if dataset == "daily" else "5m"
    meta: Dict[str, Any] = {}
    if args.symbols_file:
        syms = read_symbols_file(Path(args.symbols_file))
        source = {"kind": "symbols_file", "name": Path(args.symbols_file).name}
    elif args.universe:
        syms, meta = read_universe_csv(Path(args.universe), exchanges=args.exchanges.split(","),
                                       only_status=args.only_status)
        source = {"kind": "universe", "name": Path(args.universe).name, "universe_sha256": meta.get("csv_sha256"),
                  "exchanges": sorted(e.strip().upper() for e in args.exchanges.split(",")), "only_status": args.only_status}
    else:
        raise RequestValidationError("give --universe <csv> or --symbols-file <txt>")
    asof = args.asof or meta.get("snapshot_date") or date.today().isoformat()
    return build_bulk_plan(syms, timeframe=tf, start=_parse_date(args.start, "--start"),
                           end=_parse_date(args.end, "--end"), asof=asof, batch_size=args.batch_size, source=source,
                           adjustment=args.adjustment)


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None, stderr: Optional[TextIO] = None,
         now_fn: Callable[[], datetime] = lambda: datetime.now(UTC), clock: Callable[[], float] = time.monotonic,
         wall_clock: Callable[[], float] = time.time, sleeper: Callable[[float], None] = time.sleep,
         transport_override: Optional[Any] = None, credential_override: Optional[AlpacaCredential] = None,
         gate_dir_override: Optional[Path] = None) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    ap = argparse.ArgumentParser(prog="python -m ml_data.pipeline.bulk_us_cli", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_u = sub.add_parser("universe", help="snapshot NASDAQ/NYSE assets (active + inactive) from /v2/assets")
    _common(p_u)
    _gov_args(p_u)
    p_u.add_argument("--exchanges", default=",".join(DEFAULT_EXCHANGES))
    p_u.add_argument("--dry-run", action="store_true")
    p_p = sub.add_parser("plan", help="print the plan, its sha256 and estimates (no network, no writes)")
    _common(p_p)
    _plan_args(p_p, dataset=None)
    p_p.add_argument("--max-rpm", type=int, default=ACCOUNT_HARD_MAX_PER_MINUTE)
    for name in ("daily", "intraday"):
        p = sub.add_parser(name, help=f"download {name} bars for the approved plan")
        _common(p)
        _plan_args(p, dataset=name)
        _gov_args(p)
        p.add_argument("--approve-plan", default=None, help="plan sha256 printed by 'plan'")
        p.add_argument("--max-requests", type=int, default=None, help="stop this session after ~N HTTP attempts")
        p.add_argument("--max-chunks", type=int, default=None, help="stop this session after N stored chunks")
        p.add_argument("--min-free-gb", type=float, default=20.0)
    p_s = sub.add_parser("status", help="progress and QA summary from the manifests (no network)")
    _common(p_s)
    p_s.add_argument("--verify", action="store_true", help="re-hash every stored file")
    args = ap.parse_args(argv)

    try:
        root = validate_destination_root(Path(args.root))
        if args.cmd == "status":
            out.write(json.dumps(store_status(root, verify=args.verify), indent=2, default=str) + "\n")
            return 0
        max_rpm = int(getattr(args, "max_rpm", ACCOUNT_HARD_MAX_PER_MINUTE))
        if not (1 <= max_rpm <= ACCOUNT_HARD_MAX_PER_MINUTE):
            raise RequestValidationError(f"--max-rpm must be 1..{ACCOUNT_HARD_MAX_PER_MINUTE}")
        if args.cmd == "plan":
            plan = _resolve_plan(args, args.dataset)
            out.write(_plan_text(plan, root, max_rpm) + "\n")
            return 0

        now = now_fn()
        o2_path, o2_base = resolve_o2_path(args.o2_auth, args.evidence_base_dir)
        if args.cmd == "universe":
            problems, o2 = check_governance(root=root, o2_path=o2_path, o2_base=o2_base, o2_id=args.o2_auth_id,
                                            owner_storage_ref=args.owner_storage_ref, timeframes=(),
                                            start_utc=None, end_utc=None, now_utc=now)
            plan = None
        else:
            plan = _resolve_plan(args, args.cmd)
            problems, o2 = check_governance(root=root, o2_path=o2_path, o2_base=o2_base, o2_id=args.o2_auth_id,
                                            owner_storage_ref=args.owner_storage_ref, timeframes=(plan.timeframe,),
                                            adjustments=(plan.adjustment,),
                                            start_utc=plan.chunks[0].start_utc,
                                            end_utc=max(c.end_utc for c in plan.chunks), now_utc=now)
            if args.approve_plan != plan.sha256:
                problems.append(f"--approve-plan must equal this plan's sha256 {plan.sha256} (run 'plan' first)")
        cred = credential_override
        if cred is None:
            if not any(v == "PRESENT" for v in inspect_alpaca_credentials().values()):
                problems.append("Alpaca credentials not found in the environment")
            else:
                cred = resolve_alpaca_credential()
        if cred is not None and not cred.is_paper:
            problems.append("paper-trading key (PK...) required; live brokerage key refused")
        if plan is not None:
            out.write(_plan_text(plan, root, max_rpm) + "\n")
        if problems:
            err.write("REFUSED (fail-closed):\n  - " + "\n  - ".join(problems) + "\n")
            return 3
        if args.cmd == "universe" and args.dry_run:
            out.write(f"DRY-RUN OK: universe snapshot would use 2 requests into {root / 'universe'}\n")
            return 0

        root.mkdir(parents=True, exist_ok=True)
        gate_raw = os.environ.get(DEFAULT_STATE_DIR_ENV, "").strip()
        gate_dir = gate_dir_override or (Path(gate_raw).expanduser() if gate_raw else None)
        owner_ref = f"bulk O2={o2.authorization_id}; owner={args.owner_storage_ref}"
        prefix = "universe" if plan is None else f"{plan.timeframe}_{plan.sha256[:12]}"
        layout = StoreLayout(root, plan.adjustment if plan is not None else ADJUSTMENT)
        rt = build_runtime(root=root, budget_dir=layout.budget_dir(), run_prefix=prefix, max_rpm=max_rpm, account_scope=args.account_scope,
                           cred=cred, owner_ref=owner_ref, clock=clock, wall_clock=wall_clock, sleeper=sleeper,
                           transport=transport_override, gate_dir=gate_dir)

        if plan is None:
            rows, raw = fetch_universe(rt.client, exchanges=args.exchanges.split(","))
            snap = now.astimezone(NY).date().isoformat()
            ud = layout.universe_dir()
            raw_b = gzip.compress(json.dumps({"fetched_utc": _iso_z(now), "assets": raw}, sort_keys=True).encode("utf-8"))
            _atomic_write_bytes(ud / f"assets_raw_{snap}.json.gz", raw_b)
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()) if rows else ["symbol"], lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
            csv_b = buf.getvalue().encode("utf-8")
            csv_path = ud / f"universe_{snap}.csv"
            _atomic_write_bytes(csv_path, csv_b)
            stats = {"rows": len(rows), "active": sum(r["status"] == "active" for r in rows),
                     "inactive": sum(r["status"] == "inactive" for r in rows),
                     "by_exchange": {e: sum(r["exchange"] == e for r in rows) for e in sorted({r["exchange"] for r in rows})},
                     "symbol_dups": sum(r["symbol_dup"] for r in rows), "etf_hint": sum(r["etf_hint"] for r in rows)}
            _atomic_write_json(ud / f"universe_{snap}.manifest.json", {
                "snapshot_date": snap, "fetched_utc": _iso_z(now), "exchanges": sorted(e.upper() for e in args.exchanges.split(",")),
                "csv": csv_path.name, "csv_sha256": hashlib.sha256(csv_b).hexdigest(),
                "raw": f"assets_raw_{snap}.json.gz", "raw_sha256": hashlib.sha256(raw_b).hexdigest(), "stats": stats,
                "caveats": ["inactive = delisted/halted per Alpaca today; listing dates are not provided",
                            "symbol_dup marks a ticker held by more than one asset id (possible reuse)",
                            "etf_hint is a name heuristic, not an authoritative security type"]})
            out.write(f"UNIVERSE OK: {csv_path}\n{json.dumps(stats, indent=2)}\n")
            return 0

        _atomic_write_json(layout.plan_file(plan), plan.to_dict())
        cal = build_verified_us_equity_calendar(calendar_id=CALENDAR_ID)
        summary = run_plan(plan, layout, rt, out=out, now_fn=now_fn, max_requests=args.max_requests,
                           max_chunks=args.max_chunks, min_free_gb=float(args.min_free_gb), calendar=cal)
        out.write("SUMMARY " + json.dumps(summary) + "\n")
        out.write("Re-run the same command to resume; completed chunks are skipped.\n")
        return 0 if summary["stopped"] is None or summary["stopped"].startswith("--max-") else 4
    except (RequestValidationError, PlanError, HoldoutAccessError, ProviderPolicyError, LicenceError, BulkError,
            RequestBudgetError, OSError) as exc:
        err.write(f"ERROR: {type(exc).__name__}: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
