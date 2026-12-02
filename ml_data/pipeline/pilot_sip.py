"""Phase 1 Historical SIP Data Pilot (20 representative XNAS/XNYS symbols, 2020-01-01 to 2026-11-27)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..charts.png import validate_chart_png
from ..charts.renderer import render_and_persist_chart_snapshot
from ..charts.snapshot import build_data_snapshot
from ..charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec
from ..storage.checkpoints import IngestionCheckpointStore
from ..storage.manifests import verify_manifest
from ..storage.parquet import read_candles_parquet
from ..universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
    load_security_master_artifacts,
)
from ..us.config import CURRENT_SESSION_RULES_VERSION, inspect_alpaca_credentials
from .corporate_actions import AdjustmentMode
from .quality import CURRENT_NORMALIZATION_SEMANTICS
from .ingestion import (
    AlpacaHistoricalIngestor,
    RetrievalStatus,
    generate_us_5m_coverage_reports,
    verify_sip_entitlement,
)
from .runner import _build_instrument_spec_version, build_default_alpaca_client
from .storage_layers import RawProviderArchive, persist_three_layer_datasets, replay_dataset

UTC = timezone.utc

# 20 representative symbols from the 93-symbol seed (10 XNAS, 10 XNYS; 0 ADRs exist in the 93-symbol seed)
PILOT_SYMBOLS_24: Tuple[str, ...] = (
    # XNAS (10)
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD",
    # XNYS (10)
    "JPM", "V", "MA", "UNH", "HD", "PG", "JNJ", "XOM", "WMT", "BAC",
)
PILOT_SYMBOLS_20: Tuple[str, ...] = PILOT_SYMBOLS_24

DEFAULT_PILOT_OUTPUT_DIR = "pilot_sip_desktop_v1"

# Second validation cohort (20 more of the 95-symbol candidate universe, none of the first 20). Eligible: in the
# candidate universe AND in the persisted 93-symbol security master (QQQ / SPY are ETFs with no master record), same
# instrument_id / MIC / Alpaca symbol in both. Then, because the seed's listing dates are placeholders
# (source_verified=False), only names listed on the same MIC under the same ticker for the whole 2020-01-01 ..
# 2026-11-27 window: no IPO / direct listing after 2020-01-01 (ABNB, COIN, PLTR, RIVN, SNOW), no ticker change
# (META, RTX), no exchange transfer in the window (HON, LIN, PANW, SHOP), no MIC disagreement with the venue (LYFT
# trades on Nasdaq, the seed says XNYS), no holding-company / spin reorganisation that splits identity (BLK, GE, MMM).
# 10 XNAS + 10 XNYS across sectors, like the first cohort.
PILOT_SYMBOLS_COHORT2: Tuple[str, ...] = (
    # XNAS (10)
    "AMGN", "BKNG", "CME", "CSCO", "INTC", "ISRG", "NFLX", "PEP", "QCOM", "SBUX",
    # XNYS (10)
    "CAT", "CRM", "CVX", "DIS", "GS", "KO", "LLY", "MCD", "T", "UPS",
)
COHORT_MARKER = "pilot_cohort.json"


@dataclass(frozen=True)
class PilotCohort:
    """One pilot cohort's symbols and the labels written into its datasets and reports."""
    cohort_id: str
    symbols: Tuple[str, ...]
    default_output_dir: str
    universe_version: str
    source_provenance: str
    universe_id: str
    execution_id: str


PILOT_COHORTS: Dict[str, PilotCohort] = {
    # cohort1: the original labels, unchanged, so existing cohort-1 datasets resume exactly as before
    "cohort1": PilotCohort("cohort1", PILOT_SYMBOLS_20, DEFAULT_PILOT_OUTPUT_DIR, "2.0.0-pilot20",
                           "pilot_20_from_93_seed_incomplete_historical", "us_pilot_20_common", "pilot_sip_20200101"),
    "cohort2": PilotCohort("cohort2", PILOT_SYMBOLS_COHORT2, "pilot_sip_cohort2_v1", "2.0.0-pilot20-cohort2",
                           "pilot_20_cohort2_from_93_seed_incomplete_historical", "us_pilot_20_cohort2_common",
                           "pilot_sip_cohort2_20200101"),
}

PILOT_START_UTC = datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)
PILOT_END_UTC = datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC)

YEAR_CHUNKS: Tuple[Tuple[str, datetime, datetime], ...] = (
    ("2020", datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2021, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2021", datetime(2021, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2022", datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2023", datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2024", datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2025", datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC), datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ("2026", datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC), PILOT_END_UTC),
)


def _configure_unbuffered_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(line_buffering=True)
            except Exception:
                pass


def _load_dotenv(dotenv_path: str | Path = ".env") -> Dict[str, Any]:
    """Load key=value pairs from .env into os.environ without overriding existing env vars or printing secrets."""
    path = Path(dotenv_path)
    if not path.is_file():
        return {"dotenv_path": str(path.resolve()), "found": False, "loaded_keys": 0}
    loaded = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return {"dotenv_path": str(path.resolve()), "found": True, "loaded_keys": loaded}


def _count_existing_files(root: str, suffix: str) -> int:
    if not os.path.isdir(root):
        return 0
    cnt = 0
    for _, _, files in os.walk(root):
        cnt += sum(1 for fn in files if fn.endswith(suffix))
    return cnt


def check_output_isolation(data_root: str, cohort: PilotCohort) -> str:
    """Refuse to write one cohort into another cohort's (or any other existing) dataset; returns the mode.

    A directory with a cohort marker accepts only that cohort with the same symbols. A directory holding pilot data
    but no marker is a dataset written before markers existed (the first cohort's runs): only cohort1 may resume it,
    and nothing is added to it. An empty or missing directory is fresh: the marker is written before any download."""
    marker = os.path.join(data_root, COHORT_MARKER)
    existing = (_count_existing_files(os.path.join(data_root, "checkpoints"), ".json")
                + _count_existing_files(os.path.join(data_root, "canonical", "manifests"), ".json")
                + _count_existing_files(os.path.join(data_root, "raw"), ""))
    if os.path.isfile(marker):
        with open(marker, encoding="utf-8") as fh:
            doc = json.load(fh)
        if doc.get("cohort_id") != cohort.cohort_id or list(doc.get("symbols") or ()) != list(cohort.symbols):
            raise RuntimeError(
                f"Output dir {data_root} belongs to pilot cohort {doc.get('cohort_id')!r} "
                f"({len(doc.get('symbols') or ())} symbols); refusing to write cohort {cohort.cohort_id!r} into it. "
                "Use a separate --output-dir.")
        return "RESUME" if existing else "FRESH_START"
    if existing:
        if cohort.cohort_id != "cohort1":
            raise RuntimeError(
                f"Output dir {data_root} already holds pilot data with no cohort marker (a first-cohort dataset); "
                f"refusing to write cohort {cohort.cohort_id!r} into it. Use a separate --output-dir.")
        return "RESUME"
    os.makedirs(data_root, exist_ok=True)
    with open(marker, "w", encoding="utf-8") as fh:
        json.dump({"cohort_id": cohort.cohort_id, "symbols": list(cohort.symbols),
                   "universe_version": cohort.universe_version, "feed": "sip"}, fh, indent=2)
    return "FRESH_START"


class _PilotProgress:
    """Thread-safe unbuffered foreground progress tracker across symbols, year chunks, and API pages.

    Every line keeps its original fields and appends: sym_chunk (this symbol's chunk k/n), retries (ingestor page
    retries + HTTP-client retries so far) and, on PAGE lines, next_page (pagination continues: yes / no)."""

    def __init__(
        self,
        total_chunks: int,
        *,
        total_symbols: int = 0,
        chunks_per_symbol: int = 0,
        client_retries: Optional[Callable[[], int]] = None,
    ) -> None:
        self.started_monotonic = time.monotonic()
        self.total_chunks = total_chunks
        self.total_symbols = total_symbols
        self.chunks_per_symbol = chunks_per_symbol
        self._client_retries = client_retries
        self._lock = threading.Lock()
        self.cumulative_rows = 0
        self.downloaded_rows = 0
        self.resumed_rows = 0
        self.chunks_finished = 0
        self.errors = 0
        self.page_retries = 0
        self.symbols_done = 0
        self.symbols_ok = 0

    def set_client_retries(self, fn: Callable[[], int]) -> None:
        self._client_retries = fn

    def retries(self) -> int:
        client = 0
        if self._client_retries is not None:
            try:
                client = self._client_retries()
            except Exception:  # noqa: BLE001 - a progress counter must never stop the download
                client = 0
        return self.page_retries + client

    def elapsed_str(self) -> str:
        return f"{time.monotonic() - self.started_monotonic:.1f}s"

    def _sc(self, sym_chunk: int) -> str:
        return f" sym_chunk={sym_chunk}/{self.chunks_per_symbol}" if sym_chunk else ""

    def log(self, message: str) -> None:
        with self._lock:
            print(message, flush=True)

    def on_chunk_start(self, *, symbol: str, yr_label: str, y_start: datetime, y_end: datetime, sym_chunk: int) -> None:
        with self._lock:
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][START] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}){self._sc(sym_chunk)} "
                f"total_cum={self.cumulative_rows} chunks={self.chunks_finished}/{self.total_chunks} "
                f"retries={self.retries()} errors={self.errors}",
                flush=True,
            )

    def on_page(
        self,
        *,
        symbol: str,
        yr_label: str,
        y_start: datetime,
        y_end: datetime,
        page: int,
        page_rows: int,
        window_cum_rows: int,
        sym_chunk: int = 0,
        page_retries: int = 0,
        next_page: Optional[bool] = None,
    ) -> None:
        with self._lock:
            self.downloaded_rows += page_rows
            self.cumulative_rows += page_rows
            self.page_retries += max(0, page_retries)
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            nxt = "" if next_page is None else f" next_page={'yes' if next_page else 'no'}"
            print(
                f"[pilot][PAGE] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page={page} page_rows={page_rows} chunk_cum={window_cum_rows} "
                f"total_cum={self.cumulative_rows} chunks={self.chunks_finished}/{self.total_chunks} "
                f"errors={self.errors}{self._sc(sym_chunk)}{nxt} retries={self.retries()}",
                flush=True,
            )

    def on_resumed(
        self,
        *,
        symbol: str,
        yr_label: str,
        y_start: datetime,
        y_end: datetime,
        rows: int,
        sym_chunk: int = 0,
    ) -> None:
        with self._lock:
            self.resumed_rows += rows
            self.cumulative_rows += rows
            self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][RESUMED] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page=ckpt rows={rows} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors}"
                f"{self._sc(sym_chunk)} retries={self.retries()}",
                flush=True,
            )

    def on_chunk_done(
        self,
        *,
        symbol: str,
        yr_label: str,
        y_start: datetime,
        y_end: datetime,
        pages: int,
        rows: int,
        status: str,
        sym_chunk: int = 0,
    ) -> None:
        with self._lock:
            self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][DONE] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"pages={pages} status={status} chunk_rows={rows} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors}"
                f"{self._sc(sym_chunk)} retries={self.retries()}",
                flush=True,
            )

    def on_error(
        self,
        *,
        symbol: str,
        yr_label: str,
        y_start: datetime,
        y_end: datetime,
        page: int,
        err: str,
        count_chunk: bool = False,
        sym_chunk: int = 0,
    ) -> None:
        with self._lock:
            self.errors += 1
            if count_chunk:
                self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][ERROR] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page={page} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors}"
                f"{self._sc(sym_chunk)} retries={self.retries()} err={err}",
                flush=True,
            )

    def on_symbol_done(self, *, symbol: str, exchange_mic: str, ok: bool, detail: str) -> None:
        with self._lock:
            self.symbols_done += 1
            self.symbols_ok += 1 if ok else 0
            print(
                f"[PILOT][SYMBOL] elapsed={self.elapsed_str()} sym={symbol} ({exchange_mic}) {detail} "
                f"status={'OK' if ok else 'FAILED'} symbols_done={self.symbols_done}/{self.total_symbols} "
                f"symbols_ok={self.symbols_ok} chunks={self.chunks_finished}/{self.total_chunks} "
                f"retries={self.retries()} errors_total={self.errors}",
                flush=True,
            )

    def final_line(self, status: str) -> str:
        with self._lock:
            return (
                f"[pilot][FINISHED] elapsed={self.elapsed_str()} status={status} "
                f"symbols_ok={self.symbols_ok}/{self.total_symbols} chunks={self.chunks_finished}/{self.total_chunks} "
                f"total_cum={self.cumulative_rows} downloaded_this_run={self.downloaded_rows} "
                f"resumed={self.resumed_rows} retries={self.retries()} errors={self.errors}"
            )


def _dir_size_bytes(path: str) -> int:
    total = 0
    if not os.path.exists(path):
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            total += os.path.getsize(os.path.join(root, fn))
    return total


# ---------------------------------------------------------------- chunk-level verification (honest counters)
CHUNK_VERIFIED = "VERIFIED"
CHUNK_FAILED = "FAILED"
CHUNK_NOT_VERIFIED = "NOT_VERIFIED"
SYMBOL_COMPLETE = "COMPLETE"
SYMBOL_PARTIAL = "PARTIALLY_VERIFIED"
SYMBOL_FAILED = "FAILED"
SYMBOL_NOT_VERIFIED = "NOT_VERIFIED"
CHUNK_VERIFICATION_DEFINITIONS = {
    "chunk": "one symbol x one requested window (pilot: one calendar year in UTC)",
    "manifest_verified": "the chunk's canonical 5m and research 5m/15m/1h manifests exist and every listed file's "
                         "SHA-256 matches (verify_manifest)",
    "replay_verified": "the chunk's archived RAW payload was re-run through quality -> canonical 5m -> 15m/1h and "
                       "reproduced the recorded quality-report hash and content digests",
    "NOT_VERIFIED": "no evidence either way (not run, raw record missing, no data returned); never counted as a pass",
    "symbol COMPLETE": "every expected chunk of the symbol VERIFIED",
    "symbol PARTIALLY_VERIFIED": "at least one chunk VERIFIED, none FAILED, at least one NOT_VERIFIED",
    "symbol FAILED": "at least one chunk FAILED",
    "symbol NOT_VERIFIED": "no chunk VERIFIED and none FAILED",
}


def _symbol_status(statuses: Sequence[str]) -> str:
    if statuses and all(s == CHUNK_VERIFIED for s in statuses):
        return SYMBOL_COMPLETE
    if any(s == CHUNK_FAILED for s in statuses):
        return SYMBOL_FAILED
    if any(s == CHUNK_VERIFIED for s in statuses):
        return SYMBOL_PARTIAL
    return SYMBOL_NOT_VERIFIED


def summarize_chunk_verification(
    chunk_records: Sequence[Mapping[str, Any]],
    symbols: Sequence[str],
    chunk_labels: Sequence[str],
    expected_by_symbol: Optional[Mapping[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    """Chunk-level manifest / replay counters over the EXPECTED grid (symbols x chunk_labels).

    ``expected_by_symbol``: per-symbol expected chunk labels (instruments listed after the window start have no
    earlier chunks); default: every symbol expects every label.

    An expected chunk with no record, or any status other than VERIFIED / FAILED, counts as NOT_VERIFIED: missing
    evidence is never success. Manifest and replay verification are counted separately."""
    known = {(str(r["symbol"]), str(r["chunk"])): r for r in chunk_records}
    exp = {s: list(expected_by_symbol[s]) if expected_by_symbol is not None else list(chunk_labels) for s in symbols}
    unexpected = sorted(set(known) - {(s, c) for s in symbols for c in exp[s]})
    if unexpected:
        raise ValueError(f"chunk records outside the expected grid: {unexpected[:5]}")
    norm = lambda v: v if v in (CHUNK_VERIFIED, CHUNK_FAILED) else CHUNK_NOT_VERIFIED  # noqa: E731
    grid: List[Dict[str, Any]] = []
    per_symbol: Dict[str, Dict[str, Any]] = {}
    for s in symbols:
        m_st: List[str] = []
        r_st: List[str] = []
        for c in exp[s]:
            rec = known.get((s, c)) or {}
            m, rp = norm(rec.get("manifest")), norm(rec.get("replay"))
            m_st.append(m)
            r_st.append(rp)
            grid.append({"symbol": s, "chunk": c, "manifest": m, "replay": rp,
                         "manifest_detail": str(rec.get("manifest_detail") or ("NO_RECORD" if not rec else "")),
                         "replay_detail": str(rec.get("replay_detail") or ("NO_RECORD" if not rec else "")),
                         "source": rec.get("source")})
        per_symbol[s] = {
            "manifest_status": _symbol_status(m_st), "replay_status": _symbol_status(r_st),
            "manifest_verified_chunks": m_st.count(CHUNK_VERIFIED), "replay_verified_chunks": r_st.count(CHUNK_VERIFIED),
            "expected_chunks": len(exp[s]),
        }
    cnt = lambda kind, st: sum(1 for g in grid if g[kind] == st)  # noqa: E731
    return {
        "expected_chunks": len(grid),
        "manifest_verified_chunks": cnt("manifest", CHUNK_VERIFIED),
        "manifest_failed_chunks": cnt("manifest", CHUNK_FAILED),
        "manifest_unverified_chunks": cnt("manifest", CHUNK_NOT_VERIFIED),
        "replay_verified_chunks": cnt("replay", CHUNK_VERIFIED),
        "replay_failed_chunks": cnt("replay", CHUNK_FAILED),
        "replay_unverified_chunks": cnt("replay", CHUNK_NOT_VERIFIED),
        "symbol_verification": per_symbol,
        "chunks": grid,
    }


# ---------------------------------------------------------------- storage accounting (definitions explicit)
STORAGE_COMPONENT_DIRS: Tuple[str, ...] = ("raw", "canonical", "research", "charts")
STORAGE_DEFINITIONS = {
    "components": "bytes under each of the four top-level dirs raw/, canonical/, research/, charts/; disjoint "
                  "SUBSETS of total, not additions to it",
    "additional_artifacts": "every other top-level dir or file under the data root (checkpoints/, "
                            "download_tracker/, reports/, the cohort marker, ...), keyed by its top-level name",
    "total": "one recursive walk of the whole data root = components_sum + additional_sum (each file counted once)",
    "timing": "measured before the summary JSON is written, so the summary file's own size is not in total; a later "
              "disk walk exceeds total by exactly that file's size",
}


def storage_accounting(data_root: str) -> Dict[str, Any]:
    """One walk of ``data_root``; every file is attributed to exactly one bucket by its top-level path component."""
    components = {k: 0 for k in STORAGE_COMPONENT_DIRS}
    additional: Dict[str, int] = {}
    total = 0
    files = 0
    if os.path.exists(data_root):
        for root, _, fnames in os.walk(data_root):
            for fn in fnames:
                full = os.path.join(root, fn)
                size = os.path.getsize(full)
                top = os.path.relpath(full, data_root).replace("\\", "/").split("/", 1)[0]
                if top in components:
                    components[top] += size
                else:
                    additional[top] = additional.get(top, 0) + size
                total += size
                files += 1
    comp_sum, add_sum = sum(components.values()), sum(additional.values())
    if comp_sum + add_sum != total:   # cannot happen with one walk; guards future edits against double counting
        raise AssertionError(f"storage accounting double-counted: {comp_sum} + {add_sum} != {total}")
    return {
        "definitions": STORAGE_DEFINITIONS,
        "components": components,
        "components_sum": comp_sum,
        "additional_artifacts": dict(sorted(additional.items())),
        "additional_sum": add_sum,
        "total": total,
        "file_count": files,
    }


def check_normalization_semantics(data_root: str) -> None:
    """Refuse to resume a dataset whose existing chunks were normalized under other semantics (e.g. the original
    pilot cohorts, written before v2): mixing them would make one dataset obey two rule sets, and re-running into an
    original pilot dir would rewrite its reports. Regenerate into a new versioned --output-dir instead."""
    man_root = os.path.join(data_root, "canonical", "manifests")
    if not os.path.isdir(man_root):
        return
    for ds in sorted(os.listdir(man_root)):
        p = os.path.join(man_root, ds, "v1.json")
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as fh:
            sem = (json.load(fh).get("quality_summary") or {}).get("normalization_semantics")
        if sem != CURRENT_NORMALIZATION_SEMANTICS:
            raise RuntimeError(
                f"{data_root} holds chunk {ds} normalized under {sem or 'legacy (pre-v2) semantics'!s}, not "
                f"{CURRENT_NORMALIZATION_SEMANTICS}; refusing to resume or write into it. Original pilot datasets are "
                "immutable: use a new versioned --output-dir.")


def cohort_plan(cohort: PilotCohort) -> List[Dict[str, Any]]:
    """The cohort's symbols resolved against the security master and the candidate universe (no network): fails
    when a symbol is missing from either, the two disagree on identity / MIC / Alpaca symbol, or the MIC has no
    verified calendar here."""
    from ..universes.us_universe import load_us_candidate_universe

    if len(set(cohort.symbols)) != len(cohort.symbols):
        raise ValueError(f"Duplicate symbols in pilot cohort {cohort.cohort_id}")
    if cohort.cohort_id != "cohort1" and set(cohort.symbols) & set(PILOT_SYMBOLS_20):
        raise ValueError(f"Cohort {cohort.cohort_id} repeats first-cohort symbols: "
                         f"{sorted(set(cohort.symbols) & set(PILOT_SYMBOLS_20))}")
    master = load_security_master_artifacts(os.path.join("ml_data", "universes", "security_master"), verify_hashes=True)
    by_sym = {s.current_ticker: s for s in master.securities.values()}
    cand = {m.symbol: m for m in load_us_candidate_universe().members}
    mic_of = {"NASDAQ": "XNAS", "NYSE": "XNYS"}
    out: List[Dict[str, Any]] = []
    for sym in cohort.symbols:
        if sym not in by_sym:
            raise ValueError(f"{sym} is not in the security master (no verified identity / MIC)")
        if sym not in cand:
            raise ValueError(f"{sym} is not in the approved candidate universe")
        s, c = by_sym[sym], cand[sym]
        provider = (c.mapping_history[0] or {}).get("provider_symbol") if c.mapping_history else None
        if c.instrument_id != s.instrument_id or mic_of.get(c.exchange) != s.exchange_mic or provider != sym:
            raise ValueError(f"{sym}: candidate universe and security master disagree "
                             f"({c.instrument_id} {c.exchange} {provider} vs {s.instrument_id} {s.exchange_mic})")
        if s.exchange_mic not in ("XNAS", "XNYS"):
            raise ValueError(f"{sym}: exchange MIC {s.exchange_mic} has no verified calendar in the pilot")
        out.append({"symbol": sym, "instrument_id": s.instrument_id, "exchange_mic": s.exchange_mic,
                     "security_type": s.security_type.value, "provider_symbol": provider})
    return out


def run_pilot(
    *,
    output_dir: Optional[str] = None,
    feed: str = "sip",
    workers: int = 4,
    requests_per_second: float = 3.0,
    dotenv_path: str = ".env",
    allow_partial: bool = False,
    cohort: str = "cohort1",
) -> Dict[str, Any]:
    _configure_unbuffered_console()
    if feed != "sip":
        raise ValueError(f"Authoritative SIP pilot requires --feed sip (got {feed!r}); silent IEX fallback is forbidden")
    if cohort not in PILOT_COHORTS:
        raise ValueError(f"Unknown pilot cohort {cohort!r} (known: {sorted(PILOT_COHORTS)})")
    co = PILOT_COHORTS[cohort]
    symbols = co.symbols
    cohort_plan(co)

    data_root = os.path.abspath(output_dir or co.default_output_dir)
    mode_str = check_output_isolation(data_root, co)   # before credentials or any download
    check_normalization_semantics(data_root)           # never resume / overwrite a legacy-semantics dataset
    dotenv_info = _load_dotenv(dotenv_path)
    cred_report = inspect_alpaca_credentials()
    ckpt_dir = os.path.join(data_root, "checkpoints")
    raw_dir = os.path.join(data_root, "raw", "us_5m_sip")
    canonical_root = os.path.join(data_root, "canonical")
    research_root = os.path.join(data_root, "research")
    chart_root = os.path.join(data_root, "charts")
    reports_dir = os.path.join(data_root, "reports")

    existing_ckpts = _count_existing_files(ckpt_dir, ".json")
    existing_manifests = _count_existing_files(os.path.join(canonical_root, "manifests"), ".json")

    progress = _PilotProgress(total_chunks=len(symbols) * len(YEAR_CHUNKS), total_symbols=len(symbols),
                              chunks_per_symbol=len(YEAR_CHUNKS))
    progress.log(
        f"[pilot][INIT] mode={mode_str} feed={feed} cohort={co.cohort_id} symbols={len(symbols)} "
        f"chunks={len(symbols) * len(YEAR_CHUNKS)} "
        f"range={PILOT_START_UTC.date().isoformat()}..{PILOT_END_UTC.date().isoformat()} "
        f"output_dir={data_root} existing_ckpts={existing_ckpts} existing_manifests={existing_manifests} "
        f"dotenv_found={dotenv_info['found']} creds={json.dumps(cred_report, sort_keys=True)}"
    )
    progress.log(f"[pilot][COHORT] {co.cohort_id}: {' '.join(symbols)}")

    base_master = load_security_master_artifacts(os.path.join("ml_data", "universes", "security_master"), verify_hashes=True)
    pilot_secs: List[SecurityMasterRecord] = []
    pilot_listings: List[ListingPeriodRecord] = []
    pilot_mappings: List[SymbolMappingRecord] = []

    by_sym = {s.current_ticker: s for s in base_master.securities.values()}
    for sym in symbols:
        s0 = by_sym[sym]
        pilot_secs.append(
            SecurityMasterRecord(
                instrument_id=s0.instrument_id,
                issuer_id=s0.issuer_id,
                security_type=s0.security_type,
                exchange_mic=s0.exchange_mic,
                currency=s0.currency,
                primary_listing_id=s0.primary_listing_id,
                current_ticker=s0.current_ticker,
                historical_tickers=(s0.current_ticker,),
                listing_effective_utc=PILOT_START_UTC,
                delisting_effective_utc=None,
                lifecycle_state=InstrumentLifecycle.ACTIVE,
                corporate_action_refs=(),
                source_provenance=co.source_provenance,
                source_verified=False,
                share_class=s0.share_class,
                security_id=s0.security_id,
            )
        )
        pilot_listings.append(
            ListingPeriodRecord(
                instrument_id=s0.instrument_id,
                issuer_id=s0.issuer_id,
                exchange_mic=s0.exchange_mic,
                security_type=s0.security_type,
                primary_listing_id=s0.primary_listing_id,
                effective_start_utc=PILOT_START_UTC,
                effective_end_utc=None,
                listing_status="LISTED",
                source_provenance=co.source_provenance,
                source_verified=False,
            )
        )
        pilot_mappings.append(
            SymbolMappingRecord(
                instrument_id=s0.instrument_id,
                ticker=s0.current_ticker,
                exchange_mic=s0.exchange_mic,
                effective_start_utc=PILOT_START_UTC,
                effective_end_utc=None,
                mapping_reason="INITIAL_LISTING",
                source_provenance=co.source_provenance,
            )
        )

    pilot_master = PointInTimeSecurityMaster(
        securities=pilot_secs,
        listing_history=pilot_listings,
        symbol_mappings=pilot_mappings,
        universe_version=co.universe_version,
        has_verified_historical_listings=False,
    )
    pit_snap = pilot_master.reconstruct_universe_at(PILOT_END_UTC)

    client = build_default_alpaca_client()
    if client is None:
        raise RuntimeError(
            "Alpaca client failed to initialize from environment/.env "
            f"(status={json.dumps(cred_report, sort_keys=True)})"
        )
    progress.set_client_retries(lambda: client.retry_count)
    ent = verify_sip_entitlement(
        client,
        probe_start_utc=datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
        probe_end_utc=datetime(2026, 11, 25, 15, 0, tzinfo=UTC),
    )
    progress.log(f"[pilot][SIP] status={ent.status} feed={ent.feed} details={ent.details}")
    if not ent.entitled:
        raise RuntimeError(f"SIP entitlement failed (IEX fallback forbidden): {ent}")

    from .download_tracker import DownloadIntegrityTracker

    ckpt_store = IngestionCheckpointStore(ckpt_dir)
    raw_archive = RawProviderArchive(raw_dir)
    download_tracker = DownloadIntegrityTracker(os.path.join(data_root, "download_tracker"))
    stop_event = threading.Event()

    ingestor = AlpacaHistoricalIngestor(
        client=client,
        checkpoint_store=ckpt_store,
        download_tracker=download_tracker,
        execution_id=co.execution_id,
        feed="sip",
        adjustment="raw",
        requests_per_second=requests_per_second,
    )
    calendars = {
        "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
        "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
    }

    def _replay_chunk(raw_rec: Any, q_rep: Any, can_man: Any, res_mans: Any, can_man_path: str,
                      sec: SecurityMasterRecord, cal: USEquityCalendarAdapter) -> Tuple[str, str]:
        """Replay one chunk RAW -> quality -> canonical -> 15m/1h; (VERIFIED|FAILED, detail). Never raises."""
        try:
            rep = replay_dataset(
                raw_archive=raw_archive,
                raw_record=raw_rec,
                exchange=sec.exchange_mic,
                expected_historical_tickers=(sec.current_ticker,),
                calendar=cal,
                expected_manifest=can_man,
                feed="sip",
                expected_quality_report=q_rep,
                adjustment_mode=AdjustmentMode.RAW,
                research_manifests=res_mans,
                partial_policy="MARK",
                manifest_path=can_man_path,
                require_verified_calendar=True,
            )
        except Exception as exc:  # noqa: BLE001
            return CHUNK_FAILED, f"REPLAY_ERROR: {str(exc)[:300]}"
        return (CHUNK_VERIFIED, "MATCH") if rep.reproducible else (CHUNK_FAILED, str(rep.details)[:300])

    def _process_symbol(sec: SecurityMasterRecord) -> Dict[str, Any]:
        cal = calendars[sec.exchange_mic]
        sym_bars_5m = 0
        sym_15m = 0
        sym_1h = 0
        sym_missing = 0
        sym_dup = 0
        sym_ooo = 0
        sym_inv = 0
        sym_no_trade = 0
        sym_earliest: List[str] = []
        sym_latest: List[str] = []
        sym_all_can_paths: List[str] = []
        sym_last_can_man = None
        sym_replay_ok = True
        sym_statuses: List[str] = []
        sym_errors: List[str] = []

        chunk_recs: List[Dict[str, Any]] = []
        rejected_tot: Optional[Dict[str, int]] = {}

        def _add_rejected(rb: Any) -> None:
            nonlocal rejected_tot
            if rejected_tot is None:
                return
            if not isinstance(rb, dict):
                rejected_tot = None          # a legacy chunk did not record its rejections: unknown, not zero
                return
            for k, v in rb.items():
                rejected_tot[k] = rejected_tot.get(k, 0) + int(v)

        for sym_chunk, (yr_label, y_start, y_end) in enumerate(YEAR_CHUNKS, start=1):
            if stop_event.is_set():
                raise InterruptedError("Pilot stopped by user interrupt")

            crec: Dict[str, Any] = {"symbol": sec.current_ticker, "chunk": yr_label, "source": "DOWNLOADED",
                                    "manifest": CHUNK_NOT_VERIFIED, "replay": CHUNK_NOT_VERIFIED,
                                    "manifest_detail": "", "replay_detail": ""}
            chunk_recs.append(crec)
            ds_base = f"pilot_{sec.current_ticker.lower()}_{yr_label}"
            can_man_path = os.path.join(canonical_root, "manifests", f"{ds_base}_can_5m", "v1.json")
            res5m_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_5m", "v1.json")
            res15_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_15m", "v1.json")
            res1h_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_1h", "v1.json")
            if os.path.isfile(can_man_path) and os.path.isfile(res5m_man_path) and os.path.isfile(res15_man_path) and os.path.isfile(res1h_man_path):
                crec["source"] = "RESUMED"
                try:
                    can_man = verify_manifest(can_man_path)
                    res5_man = verify_manifest(res5m_man_path)
                    res15_man = verify_manifest(res15_man_path)
                    res1h_man = verify_manifest(res1h_man_path)
                except Exception as exc:  # noqa: BLE001 - a bad manifest is a FAILED chunk, never a crash or a pass
                    crec["manifest"], crec["manifest_detail"] = CHUNK_FAILED, str(exc)[:300]
                    crec["replay_detail"] = "MANIFEST_FAILED"
                    sym_statuses.append(f"{yr_label}:MANIFEST_FAILED")
                    sym_errors.append(f"{yr_label}: manifest verification failed: {str(exc)[:200]}")
                    continue
                crec["manifest"] = CHUNK_VERIFIED
                qs = can_man.quality_summary or {}
                sym_statuses.append(f"{yr_label}:RESUMED")
                sym_bars_5m += int(can_man.row_count)
                sym_missing += int(can_man.missing_timestamps_count)
                sym_dup += int(can_man.duplicate_count)
                sym_ooo += int(qs.get("out_of_order_count", 0))
                sym_inv += int(can_man.invalid_count)
                sym_no_trade += int(qs.get("valid_no_trade_count", 0))
                _add_rejected(qs.get("rejected_by_reason"))
                if can_man.actual_start_utc:
                    sym_earliest.append(can_man.actual_start_utc)
                if can_man.actual_end_utc:
                    sym_latest.append(can_man.actual_end_utc)
                sym_all_can_paths.extend(can_man.file_paths)
                sym_last_can_man = can_man
                sym_15m += int(res15_man.row_count)
                sym_1h += int(res1h_man.row_count)
                raw_rec_r = raw_archive.load_record(symbol=sec.current_ticker, instrument_id=sec.instrument_id,
                                                    requested_start_utc=y_start, requested_end_utc=y_end)
                if raw_rec_r is None:
                    crec["replay_detail"] = "RAW_RECORD_NOT_FOUND"        # stays NOT_VERIFIED
                else:
                    crec["replay"], crec["replay_detail"] = _replay_chunk(
                        raw_rec_r, None, can_man, {"5m": res5_man, "15m": res15_man, "1h": res1h_man},
                        can_man_path, sec, cal)
                progress.on_resumed(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    rows=int(can_man.row_count),
                    sym_chunk=sym_chunk,
                )
                continue

            progress.on_chunk_start(symbol=sec.current_ticker, yr_label=yr_label, y_start=y_start, y_end=y_end,
                                    sym_chunk=sym_chunk)

            def _chunk_cb(ev: Dict[str, Any], _yr: str = yr_label, _ys: datetime = y_start, _ye: datetime = y_end,
                          _k: int = sym_chunk) -> None:
                if ev.get("event") == "page":
                    progress.on_page(
                        symbol=str(ev["symbol"]),
                        yr_label=_yr,
                        y_start=_ys,
                        y_end=_ye,
                        page=int(ev["page"]),
                        page_rows=int(ev["page_rows"]),
                        window_cum_rows=int(ev["window_cumulative_rows"]),
                        sym_chunk=_k,
                        page_retries=int(ev.get("retries") or 0),
                        next_page=ev.get("next_page"),
                    )
                elif ev.get("event") == "error":
                    msg = str(ev.get("error") or "unknown error")
                    sym_errors.append(f"{_yr}: {msg}")
                    progress.on_error(
                        symbol=str(ev["symbol"]),
                        yr_label=_yr,
                        y_start=_ys,
                        y_end=_ye,
                        page=int(ev.get("page") or 0),
                        err=msg,
                        count_chunk=False,
                        sym_chunk=_k,
                    )

            try:
                ret = ingestor.fetch_instrument_5m(
                    sec,
                    symbol_mappings=pilot_master.symbol_mappings,
                    start_utc=y_start,
                    end_utc=y_end,
                    calendar=cal,
                    require_verified_calendar=True,
                    progress_callback=_chunk_cb,
                    stop_event=stop_event,
                )
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)[:200]
                sym_statuses.append(f"{yr_label}:ERROR")
                sym_errors.append(f"{yr_label}: {err_msg}")
                crec["manifest"], crec["manifest_detail"] = CHUNK_FAILED, f"FETCH_ERROR: {err_msg}"
                crec["replay"], crec["replay_detail"] = CHUNK_FAILED, "FETCH_ERROR"
                progress.on_error(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    page=0,
                    err=err_msg,
                    count_chunk=True,
                    sym_chunk=sym_chunk,
                )
                continue

            if ret.status in (RetrievalStatus.ACCESS_UNAVAILABLE.value, RetrievalStatus.FEED_MISMATCH.value, RetrievalStatus.INVALID_RESPONSE.value):
                sym_errors.append(f"{yr_label}: {ret.status} ({ret.error_message})")

            sym_statuses.append(f"{yr_label}:{ret.status}")
            if not ret.raw_bars:
                crec["manifest_detail"] = crec["replay_detail"] = f"NO_RAW_BARS ({ret.status})"   # stays NOT_VERIFIED
                progress.on_chunk_done(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    pages=ret.pages_fetched,
                    rows=0,
                    status=ret.status,
                    sym_chunk=sym_chunk,
                )
                continue

            if stop_event.is_set():
                raise InterruptedError("Pilot stopped before persisting chunk")

            req_meta = {
                "provider": "alpaca",
                "endpoint": ret.endpoint,
                "request_ids": list(ret.request_ids),
                "page_tokens": list(ret.page_tokens),
                "pages_fetched": ret.pages_fetched,
                "pagination_complete": ret.pagination_complete,
                "retrieval_timestamp_utc": ret.retrieval_timestamp_utc,
                "response_status": ret.response_status,
            }
            raw_rec, q_rep, can_man, res_mans = persist_three_layer_datasets(
                raw_archive=raw_archive,
                canonical_root=canonical_root,
                research_root=research_root,
                instrument_id=sec.instrument_id,
                symbol=sec.current_ticker,
                exchange=sec.exchange_mic,
                expected_historical_tickers=(sec.current_ticker,),
                raw_bars=ret.raw_bars,
                calendar=cal,
                requested_start_utc=y_start,
                requested_end_utc=y_end,
                dataset_id=ds_base,
                dataset_version="v1",
                universe_version=pilot_master.universe_version,
                feed="sip",
                adjustment_mode=AdjustmentMode.RAW,
                partial_policy="MARK",
                request_metadata=req_meta,
                raw_pages=ret.raw_pages or None,
                require_verified_calendar=True,
                partition_granularity="month",
                download_tracker=download_tracker,
                chunk_ids=ret.chunk_ids,
                normalization_semantics=CURRENT_NORMALIZATION_SEMANTICS,
            )
            try:
                verify_manifest(can_man_path)
                for _tf in ("5m", "15m", "1h"):
                    verify_manifest(os.path.join(research_root, "manifests", f"{ds_base}_res_{_tf}", "v1.json"))
                crec["manifest"] = CHUNK_VERIFIED
            except Exception as exc:  # noqa: BLE001 - recorded as a FAILED chunk, never a pass
                crec["manifest"], crec["manifest_detail"] = CHUNK_FAILED, str(exc)[:300]
                sym_errors.append(f"{yr_label}: manifest verification failed: {str(exc)[:200]}")
            # every chunk is replayed, not a sample: replay evidence is per chunk
            crec["replay"], crec["replay_detail"] = _replay_chunk(raw_rec, q_rep, can_man, res_mans, can_man_path, sec, cal)
            _add_rejected((can_man.quality_summary or {}).get("rejected_by_reason"))

            sym_bars_5m += q_rep.valid_unique_row_count
            sym_missing += q_rep.missing_expected_bars
            sym_dup += q_rep.duplicate_count
            sym_ooo += q_rep.out_of_order_count
            sym_inv += q_rep.invalid_ohlcv_count + q_rep.impossible_ohlc_count + q_rep.invalid_timestamp_count
            sym_no_trade += q_rep.valid_no_trade_count
            if ret.earliest_ts_utc:
                sym_earliest.append(ret.earliest_ts_utc)
            if ret.latest_ts_utc:
                sym_latest.append(ret.latest_ts_utc)
            sym_all_can_paths.extend(can_man.file_paths)
            sym_last_can_man = can_man
            sym_15m += sum(len(read_candles_parquet(p)) for p in res_mans["15m"].file_paths)
            sym_1h += sum(len(read_candles_parquet(p)) for p in res_mans["1h"].file_paths)
            progress.on_chunk_done(
                symbol=sec.current_ticker,
                yr_label=yr_label,
                y_start=y_start,
                y_end=y_end,
                pages=ret.pages_fetched,
                rows=q_rep.valid_unique_row_count,
                status=ret.status,
                sym_chunk=sym_chunk,
            )

        sym_ver = summarize_chunk_verification(chunk_recs, [sec.current_ticker], [y for y, _, _ in YEAR_CHUNKS])
        sym_manifest_status = sym_ver["symbol_verification"][sec.current_ticker]["manifest_status"]
        sym_replay_status = sym_ver["symbol_verification"][sec.current_ticker]["replay_status"]
        sym_replay_ok = sym_replay_status == SYMBOL_COMPLETE   # every chunk replayed and reproducible

        chart_ok = False
        chart_id = None
        if sym_all_can_paths and sym_last_can_man is not None and not stop_event.is_set():
            try:
                tail_paths = sym_last_can_man.file_paths[-3:]
                tail_candles = sorted(
                    (c for fp in tail_paths for c in read_candles_parquet(fp) if c.timestamp_end_utc <= PILOT_END_UTC),
                    key=lambda c: c.timestamp_start_utc,
                )
                if tail_candles:
                    inst_spec = _build_instrument_spec_version(sec, PILOT_START_UTC)
                    vis = tail_candles[-200:]
                    warm = tail_candles[: max(0, len(tail_candles) - len(vis))]
                    ds_pre = build_data_snapshot(
                        instrument_id=sec.instrument_id,
                        timeframe="5m",
                        decision_timestamp_utc=vis[-1].timestamp_end_utc,
                        availability_mode=AVAILABILITY_AS_KNOWN,
                        visible_candles=vis,
                        warmup_candles=warm,
                        dataset_manifest=sym_last_can_man,
                        instrument_spec_version=inst_spec,
                    )
                    cspec = ChartSpec.create(
                        instrument_id=sec.instrument_id,
                        timeframe="5m",
                        decision_timestamp_utc=vis[-1].timestamp_end_utc,
                        data_snapshot_id=ds_pre.data_snapshot_id,
                        display_timezone="America/New_York",
                        allowed_sessions=("PRE_MARKET", "REGULAR", "POST_MARKET"),
                        warmup_candle_count=len(warm),
                    )
                    inst_chart_dir = os.path.join(chart_root, sec.current_ticker)
                    c_man, _, parity = render_and_persist_chart_snapshot(
                        partition_paths=tail_paths,
                        spec=cspec,
                        dataset_manifest=sym_last_can_man,
                        spec_version=inst_spec,
                        output_dir=inst_chart_dir,
                        created_at_utc=vis[-1].timestamp_end_utc,
                    )
                    assert c_man.image_path is not None
                    with open(os.path.join(inst_chart_dir, c_man.image_path), "rb") as _fh:
                        validate_chart_png(_fh.read(), width_px=c_man.width_px, height_px=c_man.height_px)
                    chart_ok = parity.parity_ok
                    chart_id = c_man.chart_snapshot_id
            except Exception as exc:  # noqa: BLE001
                sym_errors.append(f"CHART: {str(exc)[:200]}")
                chart_ok = False

        progress.on_symbol_done(
            symbol=sec.current_ticker,
            exchange_mic=sec.exchange_mic,
            ok=sym_bars_5m > 0 and sym_replay_ok and chart_ok,   # the summary's succeeded-symbol rule
            detail=(f"5m={sym_bars_5m} 15m={sym_15m} 1h={sym_1h} dup={sym_dup} ooo={sym_ooo} inv={sym_inv} "
                    f"replay={sym_replay_ok} chart={chart_ok} errors={len(sym_errors)}"),
        )
        return {
            "row": {
                "symbol": sec.current_ticker,
                "instrument_id": sec.instrument_id,
                "exchange_mic": sec.exchange_mic,
                "security_type": sec.security_type.value,
                "feed": "sip",
                "provider_access_status": "RETRIEVED" if sym_bars_5m > 0 else "NO_DATA_AVAILABLE",
                "chunk_statuses": sym_statuses,
                "bar_count_5m": sym_bars_5m,
                "missing_expected_bars": sym_missing,
                "duplicate_bars": sym_dup,
                "out_of_order_records": sym_ooo,
                "invalid_bars": sym_inv,
                "valid_no_trade_bars": sym_no_trade,
                "earliest_ts_utc": min(sym_earliest) if sym_earliest else None,
                "latest_ts_utc": max(sym_latest) if sym_latest else None,
                "reproducible": sym_replay_ok and sym_bars_5m > 0,
                "manifest_status": sym_manifest_status,
                "replay_status": sym_replay_status,
                "manifest_verified_chunks": sym_ver["manifest_verified_chunks"],
                "replay_verified_chunks": sym_ver["replay_verified_chunks"],
                "expected_chunks": sym_ver["expected_chunks"],
                # None = at least one chunk did not record its rejections (legacy): unknown, never reported as zero
                "rejected_bars_by_reason": rejected_tot,
                "rejected_bars_total": None if rejected_tot is None else sum(rejected_tot.values()),
                "chart_parity_ok": chart_ok,
                "chart_snapshot_id": chart_id,
                "errors": sym_errors,
            },
            "chunks": chunk_recs,
            "sym_15m": sym_15m,
            "sym_1h": sym_1h,
        }

    coverage_rows: List[Dict[str, Any]] = []
    total_5m_bars = 0
    total_15m_bars = 0
    total_1h_bars = 0
    manifest_ok_cnt = 0
    replay_ok_cnt = 0
    chart_ok_cnt = 0
    succeeded_syms: List[str] = []
    failed_syms: List[str] = []

    ordered_secs = sorted(pilot_master.securities.values(), key=lambda s: s.current_ticker)
    pool = ThreadPoolExecutor(max_workers=max(1, int(workers)))
    try:
        futs = [pool.submit(_process_symbol, sec) for sec in ordered_secs]
        sym_results = [f.result() for f in as_completed(futs)]
    except KeyboardInterrupt:
        stop_event.set()
        pool.shutdown(wait=True, cancel_futures=True)
        progress.log(
            f"[pilot][INTERRUPTED] elapsed={progress.elapsed_str()} total_cum={progress.cumulative_rows} "
            f"downloaded_this_run={progress.downloaded_rows} resumed={progress.resumed_rows} "
            f"chunks={progress.chunks_finished}/{progress.total_chunks} errors={progress.errors} "
            f"output_dir={data_root} :: Safe shutdown complete. Re-run the exact same command to resume from verified checkpoints."
        )
        raise
    else:
        pool.shutdown(wait=True)
    finally:
        download_tracker.close()

    sym_results.sort(key=lambda r: r["row"]["symbol"])

    error_summary: List[Dict[str, Any]] = []
    all_chunk_recs: List[Dict[str, Any]] = [c for item in sym_results for c in item["chunks"]]
    chunk_ver = summarize_chunk_verification(all_chunk_recs, list(symbols), [y for y, _, _ in YEAR_CHUNKS])
    for item in sym_results:
        r = item["row"]
        coverage_rows.append(r)
        total_5m_bars += r["bar_count_5m"]
        total_15m_bars += item["sym_15m"]
        total_1h_bars += item["sym_1h"]
        sv = chunk_ver["symbol_verification"][r["symbol"]]
        man_ok = sv["manifest_status"] == SYMBOL_COMPLETE      # all of the symbol's chunks, not "has any bars"
        rep_ok = sv["replay_status"] == SYMBOL_COMPLETE and bool(r.get("reproducible"))
        cht_ok = bool(r.get("chart_parity_ok"))
        has_bars = r["bar_count_5m"] > 0
        if man_ok:
            manifest_ok_cnt += 1
        if rep_ok:
            replay_ok_cnt += 1
        if cht_ok:
            chart_ok_cnt += 1
        if has_bars and man_ok and rep_ok and cht_ok:
            succeeded_syms.append(r["symbol"])
        else:
            failed_syms.append(r["symbol"])
            error_summary.append(
                {
                    "symbol": r["symbol"],
                    "bar_count_5m": r["bar_count_5m"],
                    "reproducible": rep_ok,
                    "manifest_status": sv["manifest_status"],
                    "replay_status": sv["replay_status"],
                    "chart_parity_ok": cht_ok,
                    "errors": list(r.get("errors") or ()),
                }
            )

    rep_json = os.path.join(reports_dir, "pilot_sip_2020_2026_coverage.json")
    rep_md = os.path.join(reports_dir, "pilot_sip_2020_2026_coverage.md")
    generate_us_5m_coverage_reports(
        universe_id=co.universe_id,
        universe_version=pilot_master.universe_version,
        universe_sha256=pit_snap.snapshot_sha256,
        rows=coverage_rows,
        requested_start_utc=PILOT_START_UTC,
        requested_end_utc=PILOT_END_UTC,
        sip_entitlement=ent,
        historical_universe_coverage_status=pit_snap.coverage_status,
        feed="sip",
        json_path=rep_json,
        md_path=rep_md,
    )

    expected_syms = len(symbols)
    is_complete = (
        not failed_syms
        and len(succeeded_syms) == expected_syms
        and manifest_ok_cnt == expected_syms
        and replay_ok_cnt == expected_syms
        and chart_ok_cnt == expected_syms
        and progress.errors == 0
        and chunk_ver["manifest_verified_chunks"] == chunk_ver["expected_chunks"]
        and chunk_ver["replay_verified_chunks"] == chunk_ver["expected_chunks"]
    )
    storage = storage_accounting(data_root)   # one walk; the summary JSON is written after it (see definitions)
    execution_status = "COMPLETE" if is_complete else ("PARTIAL" if succeeded_syms else "FAILED")

    summary = {
        "pilot_symbols_count": expected_syms,
        "cohort_id": co.cohort_id,
        "symbols": list(symbols),
        "output_dir": data_root,
        "feed": "sip",
        "execution_status": execution_status,
        "allow_partial": bool(allow_partial),
        "elapsed_seconds": round(time.monotonic() - progress.started_monotonic, 2),
        "succeeded_symbols": succeeded_syms,
        "failed_symbols": failed_syms,
        "total_5m_bars": total_5m_bars,
        "total_15m_bars": total_15m_bars,
        "total_1h_bars": total_1h_bars,
        # symbol counts are COMPLETE symbols only: every one of the symbol's chunks verified
        "manifest_verified_symbols": manifest_ok_cnt,
        "replay_verified_symbols": replay_ok_cnt,
        "chart_verified_symbols": chart_ok_cnt,
        "expected_chunks": chunk_ver["expected_chunks"],
        "manifest_verified_chunks": chunk_ver["manifest_verified_chunks"],
        "manifest_failed_chunks": chunk_ver["manifest_failed_chunks"],
        "manifest_unverified_chunks": chunk_ver["manifest_unverified_chunks"],
        "replay_verified_chunks": chunk_ver["replay_verified_chunks"],
        "replay_failed_chunks": chunk_ver["replay_failed_chunks"],
        "replay_unverified_chunks": chunk_ver["replay_unverified_chunks"],
        "symbol_verification": chunk_ver["symbol_verification"],
        "chunk_verification": chunk_ver["chunks"],
        "verification_definitions": CHUNK_VERIFICATION_DEFINITIONS,
        "normalization_semantics": CURRENT_NORMALIZATION_SEMANTICS,
        "session_rules_version": CURRENT_SESSION_RULES_VERSION,
        "error_count": progress.errors,
        "retry_count": progress.retries(),
        "error_summary": error_summary,
        # unchanged meaning: four subset components + the whole data-root walk (see storage_accounting)
        "storage_bytes": {
            "raw": storage["components"]["raw"],
            "canonical": storage["components"]["canonical"],
            "research": storage["components"]["research"],
            "charts": storage["components"]["charts"],
            "total": storage["total"],
        },
        "storage_accounting": storage,
        "coverage_json": rep_json,
        "coverage_md": rep_md,
    }
    os.makedirs(reports_dir, exist_ok=True)
    summary_path = os.path.join(reports_dir, "pilot_sip_2020_2026_summary.json")
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)
    progress.log(progress.final_line(execution_status))
    return summary


def print_dry_run(cohort: str, output_dir: Optional[str]) -> int:
    """--dry-run: the plan only (cohort, identities, MICs, chunks, output isolation). No credentials, no network,
    nothing written."""
    co = PILOT_COHORTS[cohort]
    plan = cohort_plan(co)
    data_root = os.path.abspath(output_dir or co.default_output_dir)
    marker = os.path.join(data_root, COHORT_MARKER)
    existing = (_count_existing_files(os.path.join(data_root, "checkpoints"), ".json")
                + _count_existing_files(os.path.join(data_root, "canonical", "manifests"), ".json")
                + _count_existing_files(os.path.join(data_root, "raw"), ""))
    if os.path.isfile(marker):
        with open(marker, encoding="utf-8") as fh:
            doc = json.load(fh)
        same = doc.get("cohort_id") == co.cohort_id and list(doc.get("symbols") or ()) == list(co.symbols)
        iso = ("RESUME (same cohort marker)" if same else
               f"REFUSED: dir belongs to cohort {doc.get('cohort_id')!r}")
    elif existing:
        iso = "RESUME (first-cohort dataset)" if co.cohort_id == "cohort1" else "REFUSED: dir holds first-cohort data"
    else:
        iso = "FRESH_START (new, empty dir)"
    print(f"[pilot][DRY-RUN] cohort={co.cohort_id} feed=sip symbols={len(plan)} years={len(YEAR_CHUNKS)} "
          f"chunks={len(plan) * len(YEAR_CHUNKS)} range={PILOT_START_UTC.date().isoformat()}.."
          f"{PILOT_END_UTC.date().isoformat()}", flush=True)
    print(f"[pilot][DRY-RUN] output_dir={data_root} existing_files={existing} isolation={iso}", flush=True)
    for row in plan:
        print(f"[pilot][DRY-RUN]   {row['symbol']:<6} {row['exchange_mic']} {row['security_type']} "
              f"alpaca={row['provider_symbol']} {row['instrument_id']}", flush=True)
    return 1 if iso.startswith("REFUSED") else 0


def evaluate_pilot_cli_exit(
    summary: Optional[Dict[str, Any]],
    *,
    allow_partial: bool = False,
    summary_path: Optional[str] = None,
) -> Tuple[str, int, List[str]]:
    """Fail-closed CLI status/exit-code evaluator for pilot & regression tests."""
    errors: List[str] = []
    if not isinstance(summary, dict):
        return "FAILED", 1, ["MISSING_SUMMARY"]
    if summary_path is not None and not os.path.isfile(summary_path):
        errors.append(f"MISSING_SUMMARY_FILE:{summary_path}")

    req = int(summary.get("pilot_symbols_count") or len(PILOT_SYMBOLS_20))
    succ = list(summary.get("succeeded_symbols") or ())
    failed = list(summary.get("failed_symbols") or ())
    err_cnt = int(summary.get("error_count") or 0)
    man_ok = int(summary.get("manifest_verified_symbols") or 0)
    rep_ok = int(summary.get("replay_verified_symbols") or 0)
    cht_ok = int(summary.get("chart_verified_symbols") or 0)

    if failed:
        errors.append(f"FAILED_SYMBOLS:{failed}")
    if len(succ) != req:
        errors.append(f"INCOMPLETE_SYMBOLS:{len(succ)}/{req}")
    if man_ok != req:
        errors.append(f"MANIFEST_UNVERIFIED:{man_ok}/{req}")
    if rep_ok != req:
        errors.append(f"REPLAY_UNVERIFIED:{rep_ok}/{req}")
    if cht_ok != req:
        errors.append(f"CHART_UNVERIFIED:{cht_ok}/{req}")
    if err_cnt > 0:
        errors.append(f"ERRORS_RECORDED:{err_cnt}")
    # chunk-level evidence is required: a summary without it (written before chunk counters existed) proves nothing
    # about the chunks a symbol-level count does not cover
    if "expected_chunks" not in summary:
        errors.append("CHUNK_LEVEL_EVIDENCE_MISSING")
    else:
        exp_ch = int(summary.get("expected_chunks") or 0)
        for kind in ("manifest", "replay"):
            ok_ch = int(summary.get(f"{kind}_verified_chunks") or 0)
            if exp_ch <= 0 or ok_ch != exp_ch:
                errors.append(
                    f"{kind.upper()}_CHUNKS_UNVERIFIED:{ok_ch}/{exp_ch}"
                    f"(failed={int(summary.get(f'{kind}_failed_chunks') or 0)},"
                    f"not_verified={int(summary.get(f'{kind}_unverified_chunks') or 0)})"
                )

    if not errors:
        return "COMPLETE", 0, []
    if succ and allow_partial and not any(e.startswith("MISSING_SUMMARY_FILE") for e in errors):
        return "PARTIAL", 0, errors
    return ("PARTIAL" if succ else "FAILED"), 1, errors


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_unbuffered_console()
    parser = argparse.ArgumentParser(description="Phase 1 20-Symbol Alpaca SIP Historical Pilot (Foreground)")
    parser.add_argument("--feed", default="sip", help="Must be explicit 'sip' (IEX fallback forbidden)")
    parser.add_argument(
        "--cohort",
        default="cohort1",
        choices=sorted(PILOT_COHORTS),
        help="Which 20-symbol pilot cohort (default: cohort1, the original 20)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Isolated output root directory (default: the cohort's own; cohort1: pilot_sip_desktop_v1, "
             "cohort2: pilot_sip_cohort2_v1)",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the cohort plan and output isolation check only: no credentials, no download")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent symbol workers (default: 4)")
    parser.add_argument("--rps", type=float, default=3.0, help="Max HTTP requests/second (default: 3.0)")
    parser.add_argument("--dotenv", default=".env", help="Path to .env credentials file (default: .env)")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow exit code 0 when partial symbols succeed (still reports execution_status='PARTIAL', never 'COMPLETE')",
    )
    args = parser.parse_args(argv)
    out_dir = args.output_dir or PILOT_COHORTS[args.cohort].default_output_dir
    try:
        if args.dry_run:
            if args.feed != "sip":
                raise ValueError(f"Authoritative SIP pilot requires --feed sip (got {args.feed!r})")
            return print_dry_run(args.cohort, out_dir)
        summary = run_pilot(
            output_dir=out_dir,
            feed=args.feed,
            workers=args.workers,
            requests_per_second=args.rps,
            dotenv_path=args.dotenv,
            allow_partial=bool(args.allow_partial),
            cohort=args.cohort,
        )
        sum_path = os.path.join(os.path.abspath(out_dir), "reports", "pilot_sip_2020_2026_summary.json")
        status, code, status_errors = evaluate_pilot_cli_exit(
            summary,
            allow_partial=bool(args.allow_partial),
            summary_path=sum_path,
        )
        summary["execution_status"] = status
        summary["exit_code"] = code
        summary["cli_validation_errors"] = status_errors
        print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
        return code
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(
            json.dumps({"execution_status": "FAILED", "exit_code": 1, "error": f"{type(exc).__name__}: {exc}"}, indent=2),
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
