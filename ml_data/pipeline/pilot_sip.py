"""Phase 1 Historical SIP Data Pilot (24 representative XNAS/XNYS symbols, 2020-01-01 to 2026-11-27)."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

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


def _dir_size_bytes(path: str) -> int:
    total = 0
    if not os.path.exists(path):
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            total += os.path.getsize(os.path.join(root, fn))
    return total


def run_pilot() -> Dict[str, Any]:
    base_master = load_security_master_artifacts(os.path.join("ml_data", "universes", "security_master"), verify_hashes=True)
    pilot_secs: List[SecurityMasterRecord] = []
    pilot_listings: List[ListingPeriodRecord] = []
    pilot_mappings: List[SymbolMappingRecord] = []

    by_sym = {s.current_ticker: s for s in base_master.securities.values()}
    for sym in PILOT_SYMBOLS_24:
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
                source_provenance="pilot_24_from_93_seed_incomplete_historical",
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
                source_provenance="pilot_24_from_93_seed_incomplete_historical",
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
                source_provenance="pilot_24_from_93_seed_incomplete_historical",
            )
        )

    pilot_master = PointInTimeSecurityMaster(
        securities=pilot_secs,
        listing_history=pilot_listings,
        symbol_mappings=pilot_mappings,
        universe_version="2.0.0-pilot24",
        has_verified_historical_listings=False,
    )
    pit_snap = pilot_master.reconstruct_universe_at(PILOT_END_UTC)

    client = build_default_alpaca_client()
    if client is None:
        raise RuntimeError("Alpaca client failed to initialize from environment/.env")
    ent = verify_sip_entitlement(client, probe_start_utc=datetime(2026, 11, 25, 14, 30, tzinfo=UTC), probe_end_utc=datetime(2026, 11, 25, 15, 0, tzinfo=UTC))
    if not ent.entitled:
        raise RuntimeError(f"SIP entitlement failed: {ent}")

    data_root = os.path.join("ml_data", "datasets", "pilot_sip_v1")
    ckpt_store = IngestionCheckpointStore(os.path.join(data_root, "checkpoints"))
    raw_archive = RawProviderArchive(os.path.join(data_root, "raw", "us_5m_sip"))
    canonical_root = os.path.join(data_root, "canonical")
    research_root = os.path.join(data_root, "research")
    chart_root = os.path.join(data_root, "charts")

    ingestor = AlpacaHistoricalIngestor(client=client, checkpoint_store=ckpt_store, feed="sip", adjustment="raw", requests_per_second=3.0)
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

        for yr_label, y_start, y_end in YEAR_CHUNKS:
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
                print(f"[pilot] {sec.current_ticker} {yr_label} RESUMED ({can_man.row_count} bars)", flush=True)
                continue

            ret = ingestor.fetch_instrument_5m(
                sec,
                symbol_mappings=pilot_master.symbol_mappings,
                start_utc=y_start,
                end_utc=y_end,
                calendar=cal,
                require_verified_calendar=False,
            )
            sym_statuses.append(f"{yr_label}:{ret.status}")
            if not ret.raw_bars:
                print(f"[pilot] {sec.current_ticker} {yr_label} {ret.status} (0 bars)", flush=True)
                continue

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
                raw_pages=ret.raw_pages,
                require_verified_calendar=False,
                partition_granularity="month",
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
                    require_verified_calendar=False,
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
            print(f"[pilot] {sec.current_ticker} {yr_label} DONE ({q_rep.valid_unique_row_count} bars)", flush=True)

        chart_ok = False
        chart_id = None
        if sym_all_can_paths and sym_last_can_man is not None:
            tail_paths = sym_all_can_paths[-3:]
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

        print(f"[PILOT] {sec.current_ticker} ({sec.exchange_mic}): 5m={sym_bars_5m} dup={sym_dup} ooo={sym_ooo} inv={sym_inv} replay={sym_replay_ok} chart={chart_ok}", flush=True)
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
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_process_symbol, sec) for sec in ordered_secs]
        sym_results = [f.result() for f in as_completed(futs)]
    sym_results.sort(key=lambda r: r["row"]["symbol"])

    for item in sym_results:
        r = item["row"]
        coverage_rows.append(r)
        total_5m_bars += r["bar_count_5m"]
        total_15m_bars += item["sym_15m"]
        total_1h_bars += item["sym_1h"]
        if r["bar_count_5m"] > 0:
            succeeded_syms.append(r["symbol"])
            manifest_ok_cnt += 1
            if r["reproducible"]:
                replay_ok_cnt += 1
            if r["chart_parity_ok"]:
                chart_ok_cnt += 1
        else:
            failed_syms.append(r["symbol"])

    rep_json = os.path.join("ml_data", "datasets", "reports", "pilot_sip_2020_2026_coverage.json")
    rep_md = os.path.join("ml_data", "datasets", "reports", "pilot_sip_2020_2026_coverage.md")
    generate_us_5m_coverage_reports(
        universe_id="us_pilot_24_common",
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

    summary = {
        "pilot_symbols_count": len(PILOT_SYMBOLS_24),
        "succeeded_symbols": succeeded_syms,
        "failed_symbols": failed_syms,
        "total_5m_bars": total_5m_bars,
        "total_15m_bars": total_15m_bars,
        "total_1h_bars": total_1h_bars,
        "manifest_verified_symbols": manifest_ok_cnt,
        "replay_verified_symbols": replay_ok_cnt,
        "chart_verified_symbols": chart_ok_cnt,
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
    with open(os.path.join("ml_data", "datasets", "reports", "pilot_sip_2020_2026_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)
    return summary


if __name__ == "__main__":
    print(json.dumps(run_pilot(), indent=2, sort_keys=True))
