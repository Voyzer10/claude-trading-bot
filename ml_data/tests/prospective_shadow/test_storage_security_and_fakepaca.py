"""Security boundary, AST isolation, storage circuit-breaker, and FAKEPACA smoke tests."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import pathlib
from datetime import datetime, timezone

import pyarrow.parquet as pq
import pytest

from ml_data.prospective_shadow import (
    ALLOWED_PILOT_SYMBOLS,
    FAKEPACA_SYMBOL,
    FEED_IEX,
    FEED_TEST,
    IEX_WS_URL,
    LIVE_INGESTION_ENABLED,
    MAX_PILOT_SYMBOLS,
    TEST_WS_URL,
)
from ml_data.prospective_shadow.aggregator import BarAggregator5m, IncomingBarEvent
from ml_data.prospective_shadow.client import AlpacaStreamRunner
from ml_data.prospective_shadow.config import (
    ShadowActivationBlockedError,
    ShadowConfigError,
    ShadowDataCredential,
    ShadowRuntimeConfig,
    ShadowSafetyError,
    check_data_only_http_request,
    validate_symbol_list,
)
from ml_data.prospective_shadow.storage import (
    GIB,
    ShadowStorageWriter,
    StorageCapExceededError,
    StorageCircuitBreaker,
    StorageReserveBreachError,
)


def test_default_live_ingestion_disabled_and_activation_gate_enforced():
    assert LIVE_INGESTION_ENABLED is False
    assert MAX_PILOT_SYMBOLS == 24
    assert len(ALLOWED_PILOT_SYMBOLS) == 24

    # Default config uses FAKEPACA test stream, never live IEX
    default_cfg = ShadowRuntimeConfig()
    assert default_cfg.live_ingestion_enabled is False
    assert default_cfg.ws_url == TEST_WS_URL
    assert default_cfg.symbols == (FAKEPACA_SYMBOL,)

    # Live IEX rejected without explicit activation + lock ID + T_shadow_start,
    # AND F-04 guarantees arbitrary truthy strings or env vars can NEVER unlock v2/iex
    with pytest.raises(ShadowActivationBlockedError):
        ShadowRuntimeConfig(feed=FEED_IEX, ws_url=IEX_WS_URL, symbols=ALLOWED_PILOT_SYMBOLS)

    with pytest.raises(ShadowActivationBlockedError):
        ShadowRuntimeConfig(
            feed=FEED_IEX,
            ws_url=IEX_WS_URL,
            symbols=ALLOWED_PILOT_SYMBOLS,
            live_ingestion_enabled=True,
            live_activation_approval_id="OWNER_APPROVAL_TRUTHY_BYPASS",
            t_shadow_start_utc="2026-12-07T00:00:00Z",
        )

    with pytest.raises(ShadowActivationBlockedError):
        ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,), live_ingestion_enabled=True)


def test_negative_trading_hosts_methods_and_symbol_caps():
    for forbidden_host in ("api.alpaca.markets", "paper-api.alpaca.markets", "broker-api.alpaca.markets"):
        with pytest.raises(ShadowSafetyError):
            check_data_only_http_request("GET", f"https://{forbidden_host}/v2/orders")
        with pytest.raises(ShadowSafetyError):
            ShadowRuntimeConfig(feed=FEED_IEX, ws_url=f"wss://{forbidden_host}/stream", symbols=("AAPL",))

    for bad_method in ("POST", "PUT", "DELETE", "PATCH"):
        with pytest.raises(ShadowSafetyError):
            check_data_only_http_request(bad_method, "https://data.alpaca.markets/v2/stocks/bars")

    # Symbol caps and wildcards fail closed
    with pytest.raises(ShadowConfigError):
        validate_symbol_list(["*"], feed=FEED_IEX)
    with pytest.raises(ShadowConfigError):
        validate_symbol_list(["SPY"], feed=FEED_IEX)
    with pytest.raises(ShadowConfigError):
        validate_symbol_list(list(ALLOWED_PILOT_SYMBOLS) + ["SPY"], feed=FEED_IEX)

    # Credential masking never prints secret
    cred = ShadowDataCredential(key_id="PK1234567890", secret_key="SUPER_SECRET_SHOULD_NEVER_PRINT", source="test")
    assert "SUPER_SECRET" not in repr(cred)


def test_ast_isolation_zero_h5_ml_or_order_imports():
    pkg_dir = pathlib.Path(__file__).resolve().parents[2] / "prospective_shadow"
    py_files = sorted(pkg_dir.glob("*.py"))
    assert len(py_files) == 7

    forbidden_modules = (
        "strategy_h5_research",
        "ml_data.labels",
        "ml_data.models",
        "ml_data.simulator",
        "scanner_v6",
        "v6_runtime",
    )
    forbidden_fn_names = ("place_order", "submit_order", "place_stock_order", "cancel_order")

    for fp in py_files:
        src = fp.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(fp))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(f in alias.name for f in forbidden_modules), f"{fp}: forbidden import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not any(f in mod for f in forbidden_modules), f"{fp}: forbidden from-import {mod}"
            elif isinstance(node, ast.FunctionDef):
                assert node.name not in forbidden_fn_names, f"{fp}: forbidden order function {node.name}"


def test_storage_circuit_breaker_prewrite_caps_and_secret_scrubbing(tmp_path):
    # 1. Initial free space below 30 GiB -> persistent writes disabled at init, zero files written
    low_disk = StorageCircuitBreaker(tmp_path / "low", free_bytes_fn=lambda _: 25 * GIB)
    assert low_disk.persistent_writes_enabled is False
    writer_low = ShadowStorageWriter(tmp_path / "low", circuit_breaker=low_disk)
    with pytest.raises(StorageReserveBreachError):
        writer_low.append_jsonl_record("health.jsonl", {"ok": True})
    assert not (tmp_path / "low" / "health.jsonl").exists()

    # 2. Reserve boundary: 30 GiB + 50 bytes -> write of 100 bytes MUST fail BEFORE creating file
    edge_disk = StorageCircuitBreaker(tmp_path / "edge", free_bytes_fn=lambda _: (30 * GIB) + 50)
    writer_edge = ShadowStorageWriter(tmp_path / "edge", circuit_breaker=edge_disk)
    with pytest.raises(StorageReserveBreachError):
        writer_edge.append_jsonl_record("edge.jsonl", {"msg": "x" * 100})
    assert not (tmp_path / "edge" / "edge.jsonl").exists()

    # 3. Pilot 5 GiB and Hard Stop < 10 GiB enforced BEFORE write
    cap_breaker = StorageCircuitBreaker(
        tmp_path / "cap",
        pilot_target_bytes=500,
        hard_stop_bytes=800,
        enforce_pilot_cap=True,
        free_bytes_fn=lambda _: 45 * GIB,
    )
    with pytest.raises(StorageCapExceededError):
        cap_breaker.check_before_write(600)

    hard_breaker = StorageCircuitBreaker(
        tmp_path / "hard",
        pilot_target_bytes=500,
        hard_stop_bytes=800,
        enforce_pilot_cap=False,
        free_bytes_fn=lambda _: 45 * GIB,
    )
    with pytest.raises(StorageCapExceededError):
        hard_breaker.check_before_write(800)

    # 4. Direct writes to inactive prospective_shadow_v1 refused by default
    with pytest.raises(PermissionError):
        ShadowStorageWriter(tmp_path / "prospective_shadow_v1")

    # 5. Valid append-only Parquet + checksum + secret scrubbing + stale .tmp cleanup
    ok_dir = tmp_path / "smoke_out"
    ok_breaker = StorageCircuitBreaker(ok_dir, free_bytes_fn=lambda _: 45 * GIB)
    writer = ShadowStorageWriter(ok_dir, circuit_breaker=ok_breaker)
    log_res = writer.append_jsonl_record("audit.jsonl", {"api_key": "RAW_KEY", "secret": "RAW_SEC", "status": "ok"})
    assert b"RAW_SEC" not in (ok_dir / "audit.jsonl").read_bytes()
    assert len(log_res["line_sha256"]) == 64

    agg = BarAggregator5m()
    t0 = datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc)
    agg.ingest_event(
        IncomingBarEvent.from_alpaca_ws_dict(
            {"T": "b", "S": "AAPL", "t": t0.isoformat().replace("+00:00", "Z"), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": 100},
            feed_identity=FEED_IEX,
            received_timestamp_utc=t0,
        )
    )
    bars = agg.flush_all_remaining()
    pq_res = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=bars)
    tbl = pq.read_table(pq_res["partition_path"])
    assert tbl.num_rows == 1
    assert tbl.schema.field("timestamp_start_utc").type.tz == "UTC"
    assert (ok_dir / "daily_checksums.jsonl").exists()

    # Safe rotation cleans ONLY expired .tmp files, preserving Parquet & manifests
    stale_tmp = ok_dir / "bars_iex_5m" / "2026-06" / "orphan.parquet.tmp"
    stale_tmp.write_bytes(b"stale")
    removed = writer.cleanup_stale_temp_files(max_age_seconds=0)
    assert len(removed) == 1
    assert pathlib.Path(pq_res["partition_path"]).exists()


def test_f02_path_traversal_symlink_escape_and_partition_lock(tmp_path):
    """F-02A & F-04: Reject '..', absolute destinations, symlink escapes, and canonical inactive partition."""
    safe_root = tmp_path / "shadow_test"
    breaker = StorageCircuitBreaker(safe_root, free_bytes_fn=lambda _: 45 * GIB)
    writer = ShadowStorageWriter(safe_root, circuit_breaker=breaker)

    for bad_rel in ("../outside.jsonl", "sub/../../escape.jsonl", "/tmp/abs.jsonl", ""):
        with pytest.raises(ShadowSafetyError):
            writer.append_jsonl_record(bad_rel, {"ok": True})
    assert not (tmp_path / "outside.jsonl").exists()
    assert not (tmp_path / "escape.jsonl").exists()

    # Symlink / junction escape test (tries OS symlink cleanly, skips symlink sub-check only if OS lacks privilege)
    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir(parents=True, exist_ok=True)
    safe_root.mkdir(parents=True, exist_ok=True)
    sym_link = safe_root / "link_out"
    try:
        os.symlink(outside_dir, sym_link, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(ShadowSafetyError, match="Symlink escape"):
            writer.append_jsonl_record("link_out/leak.jsonl", {"ok": True})
        assert not (outside_dir / "leak.jsonl").exists()

    # Canonical inactive prospective_shadow_v1 block (even with relative traversal or allow=True)
    repo_ps = pathlib.Path(__file__).resolve().parents[3] / "local_market_data" / "prospective_shadow_v1"
    with pytest.raises(PermissionError):
        ShadowStorageWriter(repo_ps, allow_prospective_partition_write=True)
    rel_tricky = repo_ps / ".." / "prospective_shadow_v1" / "feed_health"
    with pytest.raises(PermissionError):
        ShadowStorageWriter(rel_tricky, allow_prospective_partition_write=True)


@pytest.mark.live_integration
@pytest.mark.skipif(
    os.environ.get("V6_FAKEPACA_NETWORK_SMOKE", "").strip() != "1",
    reason="network smoke test: connects to Alpaca's test stream with ALPACA_KEY_ID / ALPACA_SECRET_KEY; "
           "opt in with V6_FAKEPACA_NETWORK_SMOKE=1 (the offline suites never reach the network)",
)
def test_fakepaca_smoke_endpoint_strictly_test_only(tmp_path):
    """Verify wss://stream.data.alpaca.markets/v2/test connection & live bar decode outside prospective_shadow_v1."""
    cfg = ShadowRuntimeConfig(
        feed=FEED_TEST,
        ws_url=TEST_WS_URL,
        symbols=(FAKEPACA_SYMBOL,),
        allow_network_fakepaca_smoke=True,
    )
    runner = AlpacaStreamRunner(runtime_config=cfg)

    k = os.environ.get("ALPACA_KEY_ID", "").strip()
    s = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    cred = ShadowDataCredential(key_id=k, secret_key=s, source="env") if (k and s) else None

    result = asyncio.run(
        runner.run_fakepaca_smoke_async(
            credential=cred,
            max_frames=10,
            timeout_seconds=70.0,
            stop_on_first_bar=True,
        )
    )
    assert result.ws_url == TEST_WS_URL
    assert result.feed == FEED_TEST
    assert result.connected is True
    assert result.authenticated is True
    assert result.subscribed is True
    assert result.bars_decoded >= 1
    assert FAKEPACA_SYMBOL in result.decoded_symbols

    smoke_writer = ShadowStorageWriter(
        tmp_path / "fakepaca_smoke_only",
        circuit_breaker=StorageCircuitBreaker(tmp_path / "fakepaca_smoke_only", free_bytes_fn=lambda _: 45 * GIB),
    )
    smoke_writer.append_jsonl_record(
        "fakepaca_smoke_result.jsonl",
        {
            "ws_url": result.ws_url,
            "connected": result.connected,
            "authenticated": result.authenticated,
            "subscribed": result.subscribed,
            "auth_error_code": result.auth_error_code,
            "frames_received": result.frames_received,
            "bars_decoded": result.bars_decoded,
        },
    )


def test_v314_storage_contamination_regression_matrix(tmp_path):
    """V3.14 Section 11: Prove zero out-of-session, forged, holiday, post-early-close, or unprovenanced bars reach storage."""
    from dataclasses import replace
    from datetime import date, timedelta
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from ml_data.prospective_shadow.aggregator import BarAggregationError
    from ml_data.prospective_shadow.client import OutOfRegularSessionFlushError

    ny_tz = ZoneInfo("America/New_York")

    def _et(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
        return datetime(y, m, d, hh, mm, tzinfo=ny_tz).astimezone(timezone.utc)

    class _FakeStorageWriter:
        def __init__(self) -> None:
            self.write_calls: int = 0
            self.physical_writes: int = 0
            self.written_batches: list = []

        def write_monthly_bars_parquet(self, *, year_month: str, feed_subdir: str, bars, **kwargs):
            self.write_calls += 1
            self.physical_writes += 1
            self.written_batches.append((year_month, feed_subdir, list(bars)))
            return {"year_month": year_month, "row_count": len(bars)}

    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    runner = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))

    # Build valid RTH bar via permissive helper then also valid early-close RTH bar via aggregator
    def _mk_5m_bar(sym: str, t_et: datetime, *, feed: str = FEED_TEST):
        local_agg = BarAggregator5m(regular_session_only=False)
        for i in range(5):
            local_agg.ingest_event(
                IncomingBarEvent.from_alpaca_ws_dict(
                    {
                        "T": "b",
                        "S": sym,
                        "t": (t_et + timedelta(minutes=i)).isoformat().replace("+00:00", "Z"),
                        "o": "190",
                        "h": "191",
                        "l": "189",
                        "c": "190.5",
                        "v": "10",
                    },
                    feed_identity=feed,
                    received_timestamp_utc=t_et + timedelta(minutes=i, seconds=1),
                )
            )
        return local_agg.flush_all_remaining()[0]

    valid_rth = _mk_5m_bar("AAPL", _et(2026, 12, 7, 9, 30))
    valid_early_final = _mk_5m_bar("AAPL", _et(2026, 11, 27, 12, 55))  # Final [12:55, 13:00) on 13:00 early close!

    # 1 & 10. Valid RTH bar & valid final RTH candle on early close reach storage cleanly
    fw = _FakeStorageWriter()
    assert runner._flush_ready_bars_to_storage(storage_writer=fw, bars=[valid_rth, valid_early_final]) == 2
    assert fw.write_calls == 2 and fw.physical_writes == 2
    assert runner.last_flush_disposition["status"] == "ACCEPTED"
    assert runner.last_flush_disposition["accepted_count"] == 2
    assert runner.last_flush_disposition["rejected_count"] == 0

    # 2, 3, 4, 5, 6. Premarket, postmarket, Nasdaq 23/5 overnight (21:00, 23:55, 03:55), holiday, post-early-close
    bad_bars = {
        "premarket": _mk_5m_bar("AAPL", _et(2026, 12, 7, 9, 25)),
        "postmarket": _mk_5m_bar("AAPL", _et(2026, 12, 7, 16, 0)),
        "nasdaq_night_2100": _mk_5m_bar("AAPL", _et(2026, 12, 7, 21, 0)),
        "nasdaq_night_2355": _mk_5m_bar("AAPL", _et(2026, 12, 7, 23, 55)),
        "nasdaq_night_0355": _mk_5m_bar("AAPL", _et(2026, 12, 8, 3, 55)),
        "holiday_christmas": _mk_5m_bar("AAPL", _et(2026, 12, 25, 10, 0)),
        "after_early_close": _mk_5m_bar("AAPL", _et(2026, 11, 27, 13, 0)),
    }
    # 7. Forged REGULAR session_identity on out-of-session timestamps (postmarket + Nasdaq 23/5 night)
    bad_bars["forged_regular_post"] = replace(bad_bars["postmarket"], session_identity="REGULAR")
    bad_bars["forged_regular_23_5"] = replace(bad_bars["nasdaq_night_2100"], session_identity="REGULAR", trading_date_ny=date(2026, 12, 8))
    # 8. Missing/empty/mismatched provenance + missing session_identity
    bad_bars["missing_provenance"] = replace(valid_rth, provenance_metadata_json="")
    bad_bars["bad_fingerprint"] = replace(
        valid_rth,
        provenance_metadata_json=json.dumps({**json.loads(valid_rth.provenance_metadata_json), "calendar_fingerprint_sha256": "0" * 64}),
    )
    bad_bars["missing_session_id"] = replace(valid_rth, session_identity="")
    # 11. 5m interval extending beyond session close ([15:55, 16:05) or [15:58, 16:03) on normal close)
    bad_bars["interval_past_close"] = replace(valid_rth, timestamp_start_utc=_et(2026, 12, 7, 15, 58), timestamp_end_utc=_et(2026, 12, 7, 16, 3), event_timestamp_utc=_et(2026, 12, 7, 15, 59))

    fw_bad = _FakeStorageWriter()
    for name, bad_bar in bad_bars.items():
        with pytest.raises((OutOfRegularSessionFlushError, BarAggregationError)):
            runner._flush_ready_bars_to_storage(storage_writer=fw_bad, bars=[bad_bar])
        assert fw_bad.write_calls == 0, f"{name} unexpectedly reached storage!"
        assert fw_bad.physical_writes == 0, f"{name} caused physical write!"
        assert runner.last_flush_disposition["rejected_count"] == 1

    # 9. Mixed batch [valid_rth, forged_regular_23_5] CANNOT smuggle either bar and preserves prior real Parquet!
    fw_mixed = _FakeStorageWriter()
    with pytest.raises(OutOfRegularSessionFlushError):
        runner._flush_ready_bars_to_storage(storage_writer=fw_mixed, bars=[valid_rth, bad_bars["forged_regular_23_5"]])
    assert fw_mixed.write_calls == 0
    assert fw_mixed.physical_writes == 0
    assert runner.last_flush_disposition["status"] == "REJECTED_OUT_OF_REGULAR_SESSION"
    assert runner.last_flush_disposition["accepted_count"] == 1
    assert runner.last_flush_disposition["rejected_count"] == 1

    # Verify previously written valid monthly Parquet remains untouched after failed mixed flush on real writer
    real_root = tmp_path / "preserve_valid_pq"
    from ml_data.prospective_shadow.storage import reset_process_storage_accounting_for_root
    reset_process_storage_accounting_for_root(real_root)
    real_writer = ShadowStorageWriter(real_root, circuit_breaker=StorageCircuitBreaker(real_root, free_bytes_fn=lambda _: 45 * GIB))
    assert runner._flush_ready_bars_to_storage(storage_writer=real_writer, bars=[valid_rth]) == 1
    pq_file = real_root / "bars_test_5m" / "2026-12" / "bars_5m_2026-12.parquet"
    before_bytes = pq_file.read_bytes()
    with pytest.raises(OutOfRegularSessionFlushError):
        runner._flush_ready_bars_to_storage(storage_writer=real_writer, bars=[valid_rth, bad_bars["nasdaq_night_2100"]])
    assert pq_file.read_bytes() == before_bytes


def test_v314_fakepaca_isolation_never_weakens_iex_or_writes_prospective(tmp_path):
    """V3.14 Section 12: FEED_TEST stays strictly isolated from v2/iex and prospective_shadow_v1."""
    cfg_test = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    runner_test = AlpacaStreamRunner(runtime_config=cfg_test)
    assert runner_test.runtime_config.ws_url == TEST_WS_URL
    assert runner_test.aggregator.regular_session_only is False  # Explicitly isolated to FEED_TEST only

    # Unquoted JSON decimal preserved & non-finite rejected on FEED_TEST
    res = runner_test.handle_json_payload(
        '[{"T":"b","S":"FAKEPACA","o":101.25,"h":102,"l":101,"c":101.75,"v":50,"t":"2026-12-07T08:00:00Z"}]',
        receive_ts_utc=datetime(2026, 12, 7, 8, 0, 1, tzinfo=timezone.utc),
    )
    assert res["bars_decoded"] == 1
    from decimal import Decimal
    assert runner_test.aggregator.flush_all_remaining()[0].open == Decimal("101.25")

    # Using FEED_TEST NEVER enables LIVE_INGESTION_ENABLED or unlocks v2/iex or writes to prospective_shadow_v1
    assert LIVE_INGESTION_ENABLED is False
    with pytest.raises(ShadowActivationBlockedError):
        ShadowRuntimeConfig(feed=FEED_IEX, ws_url=IEX_WS_URL, symbols=ALLOWED_PILOT_SYMBOLS, live_ingestion_enabled=True)

    repo_ps = pathlib.Path(__file__).resolve().parents[3] / "local_market_data" / "prospective_shadow_v1"
    # local_market_data/ is git-ignored: the inactive template exists only in a local workspace, not in a clean
    # checkout (CI). Where it exists it must be untouched; where it does not, nothing may have created it.
    if (repo_ps / "MANIFEST_TEMPLATE.json").exists():
        assert (repo_ps / "daily_checksums.jsonl").stat().st_size == 2
        assert json.loads((repo_ps / "MANIFEST_TEMPLATE.json").read_text(encoding="utf-8"))["status"] == "INACTIVE_TEMPLATE_ONLY"
    else:
        assert not repo_ps.exists()
    assert not (repo_ps / "bars_test_5m").exists()
    assert not (repo_ps / "bars_iex_5m").exists()
