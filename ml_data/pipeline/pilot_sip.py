"""Phase 1 Historical SIP Data Pilot (20 representative XNAS/XNYS symbols, 2020-01-01 to 2026-11-27)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
from ..us.config import inspect_alpaca_credentials
from .corporate_actions import AdjustmentMode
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


class _PilotProgress:
    """Thread-safe unbuffered foreground progress tracker across symbols, year chunks, and API pages."""

    def __init__(self, total_chunks: int) -> None:
        self.started_monotonic = time.monotonic()
        self.total_chunks = total_chunks
        self._lock = threading.Lock()
        self.cumulative_rows = 0
        self.downloaded_rows = 0
        self.resumed_rows = 0
        self.chunks_finished = 0
        self.errors = 0

    def elapsed_str(self) -> str:
        return f"{time.monotonic() - self.started_monotonic:.1f}s"

    def log(self, message: str) -> None:
        with self._lock:
            print(message, flush=True)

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
    ) -> None:
        with self._lock:
            self.downloaded_rows += page_rows
            self.cumulative_rows += page_rows
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][PAGE] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page={page} page_rows={page_rows} chunk_cum={window_cum_rows} "
                f"total_cum={self.cumulative_rows} chunks={self.chunks_finished}/{self.total_chunks} "
                f"errors={self.errors}",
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
    ) -> None:
        with self._lock:
            self.resumed_rows += rows
            self.cumulative_rows += rows
            self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][RESUMED] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page=ckpt rows={rows} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors}",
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
    ) -> None:
        with self._lock:
            self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][DONE] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"pages={pages} status={status} chunk_rows={rows} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors}",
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
    ) -> None:
        with self._lock:
            self.errors += 1
            if count_chunk:
                self.chunks_finished += 1
            dr = f"{y_start.date().isoformat()}..{y_end.date().isoformat()}"
            print(
                f"[pilot][ERROR] elapsed={self.elapsed_str()} sym={symbol} year={yr_label}({dr}) "
                f"page={page} total_cum={self.cumulative_rows} "
                f"chunks={self.chunks_finished}/{self.total_chunks} errors={self.errors} err={err}",
                flush=True,
            )


def _dir_size_bytes(path: str) -> int:
    total = 0
    if not os.path.exists(path):
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            total += os.path.getsize(os.path.join(root, fn))
    return total


def run_pilot(
    *,
    output_dir: str = DEFAULT_PILOT_OUTPUT_DIR,
    feed: str = "sip",
    workers: int = 4,
    requests_per_second: float = 3.0,
    dotenv_path: str = ".env",
    allow_partial: bool = False,
) -> Dict[str, Any]:
    _configure_unbuffered_console()
    if feed != "sip":
        raise ValueError(f"Authoritative SIP pilot requires --feed sip (got {feed!r}); silent IEX fallback is forbidden")

    dotenv_info = _load_dotenv(dotenv_path)
    cred_report = inspect_alpaca_credentials()
    data_root = os.path.abspath(output_dir)
    ckpt_dir = os.path.join(data_root, "checkpoints")
    raw_dir = os.path.join(data_root, "raw", "us_5m_sip")
    canonical_root = os.path.join(data_root, "canonical")
    research_root = os.path.join(data_root, "research")
    chart_root = os.path.join(data_root, "charts")
    reports_dir = os.path.join(data_root, "reports")

    existing_ckpts = _count_existing_files(ckpt_dir, ".json")
    existing_manifests = _count_existing_files(os.path.join(canonical_root, "manifests"), ".json")
    mode_str = "RESUME" if (existing_ckpts > 0 or existing_manifests > 0) else "FRESH_START"

    progress = _PilotProgress(total_chunks=len(PILOT_SYMBOLS_20) * len(YEAR_CHUNKS))
    progress.log(
        f"[pilot][INIT] mode={mode_str} feed={feed} symbols={len(PILOT_SYMBOLS_20)} "
        f"chunks={len(PILOT_SYMBOLS_20) * len(YEAR_CHUNKS)} "
        f"range={PILOT_START_UTC.date().isoformat()}..{PILOT_END_UTC.date().isoformat()} "
        f"output_dir={data_root} existing_ckpts={existing_ckpts} existing_manifests={existing_manifests} "
        f"dotenv_found={dotenv_info['found']} creds={json.dumps(cred_report, sort_keys=True)}"
    )

    base_master = load_security_master_artifacts(os.path.join("ml_data", "universes", "security_master"), verify_hashes=True)
    pilot_secs: List[SecurityMasterRecord] = []
    pilot_listings: List[ListingPeriodRecord] = []
    pilot_mappings: List[SymbolMappingRecord] = []

    by_sym = {s.current_ticker: s for s in base_master.securities.values()}
    for sym in PILOT_SYMBOLS_20:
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
                source_provenance="pilot_20_from_93_seed_incomplete_historical",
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
                source_provenance="pilot_20_from_93_seed_incomplete_historical",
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
                source_provenance="pilot_20_from_93_seed_incomplete_historical",
            )
        )

    pilot_master = PointInTimeSecurityMaster(
        securities=pilot_secs,
        listing_history=pilot_listings,
        symbol_mappings=pilot_mappings,
        universe_version="2.0.0-pilot20",
        has_verified_historical_listings=False,
    )
    pit_snap = pilot_master.reconstruct_universe_at(PILOT_END_UTC)

    client = build_default_alpaca_client()
    if client is None:
        raise RuntimeError(
            "Alpaca client failed to initialize from environment/.env "
            f"(status={json.dumps(cred_report, sort_keys=True)})"
        )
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
        execution_id=f"pilot_sip_{PILOT_START_UTC.strftime('%Y%m%d')}",
        feed="sip",
        adjustment="raw",
        requests_per_second=requests_per_second,
    )
    calendars = {
        "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
        "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
    }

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

        for yr_label, y_start, y_end in YEAR_CHUNKS:
            if stop_event.is_set():
                raise InterruptedError("Pilot stopped by user interrupt")

            ds_base = f"pilot_{sec.current_ticker.lower()}_{yr_label}"
            can_man_path = os.path.join(canonical_root, "manifests", f"{ds_base}_can_5m", "v1.json")
            res5m_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_5m", "v1.json")
            res15_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_15m", "v1.json")
            res1h_man_path = os.path.join(research_root, "manifests", f"{ds_base}_res_1h", "v1.json")
            if os.path.isfile(can_man_path) and os.path.isfile(res5m_man_path) and os.path.isfile(res15_man_path) and os.path.isfile(res1h_man_path):
                can_man = verify_manifest(can_man_path)
                verify_manifest(res5m_man_path)
                res15_man = verify_manifest(res15_man_path)
                res1h_man = verify_manifest(res1h_man_path)
                qs = can_man.quality_summary or {}
                sym_statuses.append(f"{yr_label}:RESUMED")
                sym_bars_5m += int(can_man.row_count)
                sym_missing += int(can_man.missing_timestamps_count)
                sym_dup += int(can_man.duplicate_count)
                sym_ooo += int(qs.get("out_of_order_count", 0))
                sym_inv += int(can_man.invalid_count)
                sym_no_trade += int(qs.get("valid_no_trade_count", 0))
                if can_man.actual_start_utc:
                    sym_earliest.append(can_man.actual_start_utc)
                if can_man.actual_end_utc:
                    sym_latest.append(can_man.actual_end_utc)
                sym_all_can_paths.extend(can_man.file_paths)
                sym_last_can_man = can_man
                sym_15m += int(res15_man.row_count)
                sym_1h += int(res1h_man.row_count)
                progress.on_resumed(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    rows=int(can_man.row_count),
                )
                continue

            def _chunk_cb(ev: Dict[str, Any], _yr: str = yr_label, _ys: datetime = y_start, _ye: datetime = y_end) -> None:
                if ev.get("event") == "page":
                    progress.on_page(
                        symbol=str(ev["symbol"]),
                        yr_label=_yr,
                        y_start=_ys,
                        y_end=_ye,
                        page=int(ev["page"]),
                        page_rows=int(ev["page_rows"]),
                        window_cum_rows=int(ev["window_cumulative_rows"]),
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
                progress.on_error(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    page=0,
                    err=err_msg,
                    count_chunk=True,
                )
                continue

            if ret.status in (RetrievalStatus.ACCESS_UNAVAILABLE.value, RetrievalStatus.FEED_MISMATCH.value, RetrievalStatus.INVALID_RESPONSE.value):
                sym_errors.append(f"{yr_label}: {ret.status} ({ret.error_message})")

            sym_statuses.append(f"{yr_label}:{ret.status}")
            if not ret.raw_bars:
                progress.on_chunk_done(
                    symbol=sec.current_ticker,
                    yr_label=yr_label,
                    y_start=y_start,
                    y_end=y_end,
                    pages=ret.pages_fetched,
                    rows=0,
                    status=ret.status,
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
            )
            verify_manifest(can_man_path)
            if yr_label in ("2020", "2026"):
                rep_chk = replay_dataset(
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
                if not rep_chk.reproducible:
                    sym_replay_ok = False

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
            )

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

        progress.log(
            f"[PILOT][SYMBOL] elapsed={progress.elapsed_str()} sym={sec.current_ticker} ({sec.exchange_mic}) "
            f"5m={sym_bars_5m} 15m={sym_15m} 1h={sym_1h} dup={sym_dup} ooo={sym_ooo} inv={sym_inv} "
            f"replay={sym_replay_ok} chart={chart_ok} errors={len(sym_errors)}"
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
                "chart_parity_ok": chart_ok,
                "chart_snapshot_id": chart_id,
                "errors": sym_errors,
            },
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
    for item in sym_results:
        r = item["row"]
        coverage_rows.append(r)
        total_5m_bars += r["bar_count_5m"]
        total_15m_bars += item["sym_15m"]
        total_1h_bars += item["sym_1h"]
        rep_ok = bool(r.get("reproducible"))
        cht_ok = bool(r.get("chart_parity_ok"))
        has_bars = r["bar_count_5m"] > 0
        if has_bars:
            manifest_ok_cnt += 1
        if rep_ok:
            replay_ok_cnt += 1
        if cht_ok:
            chart_ok_cnt += 1
        if has_bars and rep_ok and cht_ok:
            succeeded_syms.append(r["symbol"])
        else:
            failed_syms.append(r["symbol"])
            error_summary.append(
                {
                    "symbol": r["symbol"],
                    "bar_count_5m": r["bar_count_5m"],
                    "reproducible": rep_ok,
                    "chart_parity_ok": cht_ok,
                    "errors": list(r.get("errors") or ()),
                }
            )

    rep_json = os.path.join(reports_dir, "pilot_sip_2020_2026_coverage.json")
    rep_md = os.path.join(reports_dir, "pilot_sip_2020_2026_coverage.md")
    generate_us_5m_coverage_reports(
        universe_id="us_pilot_20_common",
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

    expected_syms = len(PILOT_SYMBOLS_20)
    is_complete = (
        not failed_syms
        and len(succeeded_syms) == expected_syms
        and manifest_ok_cnt == expected_syms
        and replay_ok_cnt == expected_syms
        and chart_ok_cnt == expected_syms
        and progress.errors == 0
    )
    execution_status = "COMPLETE" if is_complete else ("PARTIAL" if succeeded_syms else "FAILED")

    summary = {
        "pilot_symbols_count": expected_syms,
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
        "manifest_verified_symbols": manifest_ok_cnt,
        "replay_verified_symbols": replay_ok_cnt,
        "chart_verified_symbols": chart_ok_cnt,
        "error_count": progress.errors,
        "error_summary": error_summary,
        "storage_bytes": {
            "raw": _dir_size_bytes(os.path.join(data_root, "raw")),
            "canonical": _dir_size_bytes(canonical_root),
            "research": _dir_size_bytes(research_root),
            "charts": _dir_size_bytes(chart_root),
            "total": _dir_size_bytes(data_root),
        },
        "coverage_json": rep_json,
        "coverage_md": rep_md,
    }
    os.makedirs(reports_dir, exist_ok=True)
    summary_path = os.path.join(reports_dir, "pilot_sip_2020_2026_summary.json")
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)
    return summary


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
        "--output-dir",
        default=DEFAULT_PILOT_OUTPUT_DIR,
        help="Isolated output root directory (default: pilot_sip_desktop_v1)",
    )
    parser.add_argument("--workers", type=int, default=4, help="Concurrent symbol workers (default: 4)")
    parser.add_argument("--rps", type=float, default=3.0, help="Max HTTP requests/second (default: 3.0)")
    parser.add_argument("--dotenv", default=".env", help="Path to .env credentials file (default: .env)")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow exit code 0 when partial symbols succeed (still reports execution_status='PARTIAL', never 'COMPLETE')",
    )
    args = parser.parse_args(argv)
    try:
        summary = run_pilot(
            output_dir=args.output_dir,
            feed=args.feed,
            workers=args.workers,
            requests_per_second=args.rps,
            dotenv_path=args.dotenv,
            allow_partial=bool(args.allow_partial),
        )
        sum_path = os.path.join(os.path.abspath(args.output_dir), "reports", "pilot_sip_2020_2026_summary.json")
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
