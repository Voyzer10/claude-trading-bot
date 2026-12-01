"""Workstream 5, 6 & 13: Integrated Point-in-Time SIP Historical Pipeline & CLI."""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from ..calendars.us_equity import USEquityCalendarAdapter
from ..charts.overlays import OverlaySpec
from ..charts.png import validate_chart_png
from ..charts.profiles import CHART_CONTRACT_VERSION, DEFAULT_PROFILE_ID, get_profile
from ..charts.renderer import render_and_persist_chart_snapshot
from ..charts.snapshot import build_data_snapshot
from ..charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec
from ..instruments.identity import compute_spec_hash
from ..instruments.schemas import InstrumentSpecVersion
from ..storage.checkpoints import IngestionCheckpointStore
from ..storage.manifests import verify_manifest
from ..storage.parquet import read_candles_parquet
from ..universes.security_master import (
    PointInTimeSecurityMaster,
    filter_authoritative_alpaca_assets,
    load_security_master_artifacts,
    require_security_master_ready,
    validate_security_master_coverage,
)
from ..universes.us_universe import build_us_candidate_universe_v1
from ..us.client import AlpacaDataClient
from ..us.config import resolve_alpaca_credential
from ..us.exceptions import AlpacaAuthError
from .corporate_actions import AdjustmentMode, CorporateActionEvent
from .download_tracker import DownloadIntegrityTracker
from .ingestion import (
    DEFAULT_COVERAGE_JSON_PATH,
    DEFAULT_COVERAGE_MD_PATH,
    AlpacaHistoricalIngestor,
    RetrievalStatus,
    generate_us_5m_coverage_reports,
    verify_sip_entitlement,
)
from .storage_layers import RawProviderArchive, persist_three_layer_datasets, replay_dataset

DEFAULT_SECURITY_MASTER_DIR = os.path.join("ml_data", "universes", "security_master")


@dataclass(frozen=True)
class PipelineSummary:
    universe_version: str
    sip_entitlement_status: str
    historical_universe_coverage_status: str
    dry_run: bool
    instruments_total: int
    instruments_retrieved: int
    instruments_failed_or_unavailable: int
    failed_retry_queue: List[str]
    coverage_json_path: str
    coverage_md_path: str
    replay_verified_count: int
    manifest_verified_count: int
    chart_verified_count: int = 0
    partial_policy: str = "REJECT"
    adjustment_mode: str = "RAW"


def build_default_alpaca_client() -> Optional[AlpacaDataClient]:
    """Construct AlpacaDataClient from configured credentials without logging secrets; returns None if absent."""
    try:
        cred = resolve_alpaca_credential()
        return AlpacaDataClient(credential=cred)
    except (AlpacaAuthError, Exception):
        return None


def _build_instrument_spec_version(sec, effective_utc: datetime) -> InstrumentSpecVersion:
    spec_dict = {
        "instrument_id": sec.instrument_id,
        "market": "US",
        "asset_class": "EQUITY",
        "segment": "US_EQUITY",
        "exchange": sec.exchange_mic,
        "canonical_symbol": sec.current_ticker,
        "price_currency": sec.currency,
        "trading_calendar": sec.exchange_mic,
        "timezone": "America/New_York",
        "tick_size": "0.01",
        "lot_size": "1",
    }
    return InstrumentSpecVersion(
        1,
        sec.instrument_id,
        None,
        None,
        compute_spec_hash(spec_dict),
        spec_dict,
        effective_utc - timedelta(days=1),
    )


def run_phase1_pit_sip_pipeline(
    *,
    master: PointInTimeSecurityMaster,
    start_utc: datetime,
    end_utc: datetime,
    data_root: str = os.path.join("ml_data", "datasets"),
    feed: str = "sip",
    adjustment_mode: AdjustmentMode = AdjustmentMode.RAW,
    corporate_actions: Sequence[CorporateActionEvent] = (),
    dataset_version: str = "v1",
    batch_size: int = 50,
    max_concurrency: int = 4,
    dry_run: bool = False,
    client: Optional[AlpacaDataClient] = None,
    coverage_json_path: str = DEFAULT_COVERAGE_JSON_PATH,
    coverage_md_path: str = DEFAULT_COVERAGE_MD_PATH,
    partial_policy: str = "REJECT",
    render_charts: bool = True,
    use_default_client_if_none: bool = False,
    chart_overlays: Sequence[OverlaySpec] = (),
    corporate_action_coverage_complete: Optional[bool] = None,
    allow_incomplete_universe: bool = False,
    require_verified_calendar: bool = True,
) -> PipelineSummary:
    """Execute the complete PIT SIP pipeline with bounded-memory streaming, replay, and chart verification."""
    if feed != "sip":
        raise ValueError(f"Authoritative pipeline requires feed='sip' (got {feed!r}); IEX fallback forbidden")
    if partial_policy not in ("REJECT", "MARK"):
        raise ValueError(f"partial_policy must be 'REJECT' or 'MARK' (got {partial_policy!r})")
    if not master.securities:
        raise ValueError("Security master is empty; refusing pipeline execution")
    sm_gate_report = validate_security_master_coverage(
        master,
        start_utc=start_utc,
        end_utc=end_utc,
        declared_scope_symbols=([s.current_ticker for s in master.securities.values()] if allow_incomplete_universe else None),
    )
    if not dry_run:
        require_security_master_ready(sm_gate_report, allow_declared_scope=allow_incomplete_universe)

    if client is None and use_default_client_if_none:
        client = build_default_alpaca_client()

    pit_snap = master.reconstruct_universe_at(end_utc)
    entitlement = verify_sip_entitlement(client, probe_start_utc=start_utc, probe_end_utc=end_utc)
    ckpt_store = IngestionCheckpointStore(os.path.join(data_root, "checkpoints"))
    raw_archive = RawProviderArchive(os.path.join(data_root, "raw", "us_5m_sip"))
    canonical_root = os.path.join(data_root, "canonical")
    research_root = os.path.join(data_root, "research")
    chart_root = os.path.join(data_root, "charts")

    coverage_rows: List[Dict[str, Any]] = []
    ok_cnt = 0
    fail_cnt = 0
    replay_cnt = 0
    man_cnt = 0
    chart_cnt = 0
    retry_queue: List[str] = []

    if dry_run or not entitlement.entitled:
        status_str = "DRY_RUN_BLOCKED" if (dry_run and not entitlement.entitled) else ("DRY_RUN_READY" if dry_run else "ACCESS_UNAVAILABLE")
        for sec in sorted(master.securities.values(), key=lambda s: s.instrument_id):
            fail_cnt += 1
            if not entitlement.entitled:
                retry_queue.append(sec.instrument_id)
            coverage_rows.append(
                {
                    "symbol": sec.current_ticker,
                    "instrument_id": sec.instrument_id,
                    "exchange_mic": sec.exchange_mic,
                    "security_type": sec.security_type.value,
                    "feed": feed,
                    "provider_access_status": status_str,
                    "bar_count_5m": 0,
                    "missing_expected_bars": 0,
                    "duplicate_bars": 0,
                    "out_of_order_records": 0,
                    "invalid_bars": 0,
                    "earliest_ts_utc": None,
                    "latest_ts_utc": None,
                }
            )
    else:
        assert client is not None
        tracker = DownloadIntegrityTracker(os.path.join(data_root, "download_tracker"))
        ingestor = AlpacaHistoricalIngestor(
            client=client,
            checkpoint_store=ckpt_store,
            download_tracker=tracker,
            execution_id=f"runner_{dataset_version}_{start_utc.strftime('%Y%m%d')}",
            feed=feed,
            adjustment="raw",
        )
        calendars = {
            "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
            "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
        }
        for batch in ingestor.fetch_universe_5m_streaming(
            master, start_utc=start_utc, end_utc=end_utc, batch_size=batch_size, max_concurrency=max_concurrency
        ):
            for ret in batch:
                sec = master.securities[ret.instrument_id]
                if ret.status != RetrievalStatus.RETRIEVED.value or not ret.raw_bars:
                    fail_cnt += 1
                    retry_queue.append(sec.instrument_id)
                    coverage_rows.append(
                        {
                            "symbol": sec.current_ticker,
                            "instrument_id": sec.instrument_id,
                            "exchange_mic": sec.exchange_mic,
                            "security_type": sec.security_type.value,
                            "feed": feed,
                            "provider_access_status": ret.status,
                            "bar_count_5m": ret.raw_bar_count,
                            "missing_expected_bars": max(0, ret.expected_bar_count - ret.retrieved_bar_count),
                            "duplicate_bars": 0,
                            "out_of_order_records": 0,
                            "invalid_bars": 0,
                            "earliest_ts_utc": ret.earliest_ts_utc,
                            "latest_ts_utc": ret.latest_ts_utc,
                            "coverage_ratio": ret.coverage_ratio,
                            "error_message": ret.error_message,
                        }
                    )
                    continue

                cal = calendars[sec.exchange_mic]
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
                    expected_historical_tickers=ret.historical_tickers_used or (sec.current_ticker,),
                    raw_bars=ret.raw_bars,
                    calendar=cal,
                    requested_start_utc=start_utc,
                    requested_end_utc=end_utc,
                    dataset_id=f"us_{sec.current_ticker.lower()}",
                    dataset_version=dataset_version,
                    universe_version=master.universe_version,
                    feed=feed,
                    adjustment_mode=adjustment_mode,
                    corporate_actions=corporate_actions,
                    partial_policy=partial_policy,
                    request_metadata=req_meta,
                    raw_pages=ret.raw_pages,
                    corporate_action_coverage_complete=corporate_action_coverage_complete,
                    require_verified_calendar=require_verified_calendar,
                    download_tracker=tracker,
                    chunk_ids=ret.chunk_ids,
                )
                can_man_path = os.path.join(canonical_root, "manifests", can_man.dataset_id, f"{can_man.dataset_version}.json")
                if os.path.isfile(can_man_path):
                    verify_manifest(can_man_path)
                    man_cnt += 1

                chart_img_path: Optional[str] = None
                chart_img_sha: Optional[str] = None
                chart_ok: Optional[bool] = None
                if render_charts and can_man.file_paths:
                    inst_spec = _build_instrument_spec_version(sec, start_utc)
                    can_candles = sorted(
                        (c for fp in can_man.file_paths for c in read_candles_parquet(fp) if c.timestamp_end_utc <= end_utc),
                        key=lambda c: c.timestamp_start_utc,
                    )
                    if can_candles:
                        prof = get_profile(DEFAULT_PROFILE_ID)
                        vis_limit = prof.visible_candle_count
                        vis_candles = can_candles[-vis_limit:]
                        warm_candles = can_candles[: max(0, len(can_candles) - len(vis_candles))]
                        ds_pre = build_data_snapshot(
                            instrument_id=sec.instrument_id,
                            timeframe="5m",
                            decision_timestamp_utc=end_utc,
                            availability_mode=AVAILABILITY_AS_KNOWN,
                            visible_candles=vis_candles,
                            warmup_candles=warm_candles,
                            dataset_manifest=can_man,
                            instrument_spec_version=inst_spec,
                        )
                        cspec = ChartSpec.create(
                            instrument_id=sec.instrument_id,
                            timeframe="5m",
                            decision_timestamp_utc=end_utc,
                            data_snapshot_id=ds_pre.data_snapshot_id,
                            display_timezone="America/New_York",
                            overlay_specs=tuple(chart_overlays),
                        )
                        inst_chart_dir = os.path.join(chart_root, sec.current_ticker)
                        chart_man, _, parity = render_and_persist_chart_snapshot(
                            partition_paths=can_man.file_paths,
                            spec=cspec,
                            dataset_manifest=can_man,
                            spec_version=inst_spec,
                            output_dir=inst_chart_dir,
                            created_at_utc=end_utc,
                        )
                        assert chart_man.image_path is not None
                        chart_img_path = os.path.join(inst_chart_dir, chart_man.image_path)
                        with open(chart_img_path, "rb") as _img_fh:
                            validate_chart_png(_img_fh.read(), width_px=chart_man.width_px, height_px=chart_man.height_px)
                        chart_img_sha = chart_man.image_sha256
                        chart_ok = parity.parity_ok
                        if chart_ok:
                            chart_cnt += 1

                rep_chk = replay_dataset(
                    raw_archive=raw_archive,
                    raw_record=raw_rec,
                    exchange=sec.exchange_mic,
                    expected_historical_tickers=ret.historical_tickers_used or (sec.current_ticker,),
                    calendar=cal,
                    expected_manifest=can_man,
                    feed=feed,
                    expected_quality_report=q_rep,
                    corporate_actions=corporate_actions,
                    adjustment_mode=adjustment_mode,
                    research_manifests=res_mans,
                    partial_policy=partial_policy,
                    chart_image_path=chart_img_path,
                    expected_chart_image_sha256=chart_img_sha,
                    manifest_path=can_man_path if os.path.isfile(can_man_path) else None,
                    require_verified_calendar=require_verified_calendar,
                )
                if rep_chk.reproducible:
                    replay_cnt += 1

                ok_cnt += 1
                coverage_rows.append(
                    {
                        "symbol": sec.current_ticker,
                        "instrument_id": sec.instrument_id,
                        "exchange_mic": sec.exchange_mic,
                        "security_type": sec.security_type.value,
                        "feed": feed,
                        "provider_access_status": ret.status,
                        "bar_count_5m": q_rep.valid_unique_row_count,
                        "missing_expected_bars": q_rep.missing_expected_bars,
                        "duplicate_bars": q_rep.duplicate_count,
                        "out_of_order_records": q_rep.out_of_order_count,
                        "invalid_bars": q_rep.invalid_ohlcv_count + q_rep.impossible_ohlc_count + q_rep.invalid_timestamp_count,
                        "earliest_ts_utc": ret.earliest_ts_utc,
                        "latest_ts_utc": ret.latest_ts_utc,
                        "quality_report_id": q_rep.report_id,
                        "reproducible": rep_chk.reproducible,
                        "chart_parity_ok": chart_ok,
                    }
                )
        tracker.close()

    generate_us_5m_coverage_reports(
        universe_id="us_pit_common_adr",
        universe_version=master.universe_version,
        universe_sha256=pit_snap.snapshot_sha256,
        rows=coverage_rows,
        requested_start_utc=start_utc,
        requested_end_utc=end_utc,
        sip_entitlement=entitlement,
        historical_universe_coverage_status=pit_snap.coverage_status,
        feed=feed,
        json_path=coverage_json_path,
        md_path=coverage_md_path,
    )
    return PipelineSummary(
        universe_version=master.universe_version,
        sip_entitlement_status=entitlement.status,
        historical_universe_coverage_status=pit_snap.coverage_status,
        dry_run=dry_run,
        instruments_total=len(coverage_rows),
        instruments_retrieved=ok_cnt,
        instruments_failed_or_unavailable=fail_cnt,
        failed_retry_queue=retry_queue,
        coverage_json_path=coverage_json_path,
        coverage_md_path=coverage_md_path,
        replay_verified_count=replay_cnt,
        manifest_verified_count=man_cnt,
        chart_verified_count=chart_cnt,
        partial_policy=partial_policy,
        adjustment_mode=adjustment_mode.value,
    )


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    client: Optional[AlpacaDataClient] = None,
    master: Optional[PointInTimeSecurityMaster] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Phase 1 Point-in-Time US Equity SIP Data Pipeline")
    parser.add_argument("--start", required=True, help="ISO-8601 UTC start timestamp")
    parser.add_argument("--end", required=True, help="ISO-8601 UTC end timestamp")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--feed", default="sip")
    parser.add_argument("--dataset-version", default="v1")
    parser.add_argument("--universe", choices=("full", "snapshot"), default="full")
    parser.add_argument("--security-master-dir", default=DEFAULT_SECURITY_MASTER_DIR)
    parser.add_argument("--snapshot-ts", default=None)
    parser.add_argument("--allow-incomplete-universe", action="store_true")
    parser.add_argument("--smoke-test", action="store_true", help="Explicit opt-in to 95-symbol smoke-test subset")
    parser.add_argument("--partial-policy", choices=("REJECT", "MARK"), default="REJECT")
    parser.add_argument(
        "--adjustment-mode",
        choices=tuple(m.value for m in AdjustmentMode),
        default=AdjustmentMode.RAW.value,
    )
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--max-concurrency", type=int, default=4)
    parser.add_argument("--data-root", default=os.path.join("ml_data", "datasets"))
    parser.add_argument("--no-charts", action="store_true")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow non-failed exit code when partial instruments succeed (still reports PARTIAL execution_status)",
    )
    args = parser.parse_args(argv)

    if args.feed != "sip":
        raise ValueError(f"Authoritative pipeline requires --feed sip (got {args.feed!r}); IEX fallback forbidden")

    start_utc = datetime.fromisoformat(args.start.replace("Z", "+00:00")).astimezone(timezone.utc)
    end_utc = datetime.fromisoformat(args.end.replace("Z", "+00:00")).astimezone(timezone.utc)

    if master is None:
        if args.smoke_test:
            u = build_us_candidate_universe_v1()
            seed_assets = [
                {
                    "symbol": m.symbol,
                    "exchange": m.exchange,
                    "security_type": "COMMON_STOCK" if m.asset_type == "EQUITY" else "ETF",
                    "currency": m.currency,
                    "status": "active",
                }
                for m in u.members
            ]
            master = filter_authoritative_alpaca_assets(
                seed_assets,
                effective_utc=start_utc,
                source_provenance="smoke_test_95_subset",
                source_verified=False,
            )
        else:
            master = load_security_master_artifacts(args.security_master_dir, verify_hashes=True)

    if not master.securities:
        raise ValueError("Loaded security master is empty; refusing execution")

    if not args.smoke_test and args.universe in ("full", "snapshot") and not args.dry_run and not args.verify_only:
        if not master.has_verified_historical_listings and not args.allow_incomplete_universe:
            raise ValueError(
                "Authoritative security master lacks verified historical membership; "
                "refusing full/snapshot ingestion without --allow-incomplete-universe"
            )

    if args.universe == "snapshot":
        snap_ts = (
            datetime.fromisoformat(args.snapshot_ts.replace("Z", "+00:00")).astimezone(timezone.utc)
            if args.snapshot_ts
            else end_utc
        )
        master = master.filter_to_snapshot(snap_ts)
        if not master.securities:
            raise ValueError(f"Point-in-time snapshot at {snap_ts.isoformat()} contains zero active securities")

    if args.verify_only:
        snap = master.reconstruct_universe_at(end_utc)
        print(
            json.dumps(
                {
                    "mode": "verify_only",
                    "universe_version": master.universe_version,
                    "security_count": len(master.securities),
                    "coverage_status": snap.coverage_status,
                    "content_sha256": master.content_sha256(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    resolved_client = client if client is not None else build_default_alpaca_client()
    if not args.dry_run and resolved_client is None:
        raise AlpacaAuthError("Alpaca credentials are missing; refusing live SIP ingestion")

    summary = run_phase1_pit_sip_pipeline(
        master=master,
        start_utc=start_utc,
        end_utc=end_utc,
        data_root=args.data_root,
        feed=args.feed,
        adjustment_mode=AdjustmentMode(args.adjustment_mode),
        dataset_version=args.dataset_version,
        batch_size=args.batch_size,
        max_concurrency=args.max_concurrency,
        dry_run=args.dry_run,
        client=resolved_client,
        partial_policy=args.partial_policy,
        render_charts=not args.no_charts,
        allow_incomplete_universe=bool(args.allow_incomplete_universe or args.smoke_test),
        coverage_json_path=os.path.join(args.data_root, "reports", "us_5m_coverage.json"),
        coverage_md_path=os.path.join(args.data_root, "reports", "us_5m_coverage.md"),
    )
    out_doc = asdict(summary)
    if args.dry_run:
        exec_status = "DRY_RUN"
        exit_code = 0
    elif summary.instruments_failed_or_unavailable == 0 and summary.instruments_retrieved == summary.instruments_total and not summary.failed_retry_queue:
        exec_status = "COMPLETE"
        exit_code = 0
    elif summary.instruments_retrieved > 0:
        exec_status = "PARTIAL"
        exit_code = 0 if args.allow_partial else 1
    else:
        exec_status = "FAILED"
        exit_code = 1
    out_doc["execution_status"] = exec_status
    out_doc["allow_partial"] = bool(args.allow_partial)
    out_doc["exit_code"] = exit_code
    print(json.dumps(out_doc, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
