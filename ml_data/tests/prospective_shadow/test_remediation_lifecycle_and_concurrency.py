"""Deterministic regression tests for F-02 storage concurrency/merge & F-03 continuous session lifecycle."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from typing import Any, List

import aiohttp
import pyarrow.parquet as pq
import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.prospective_shadow import FAKEPACA_SYMBOL, FEED_IEX, FEED_TEST, TEST_WS_URL
from ml_data.prospective_shadow.aggregator import BarAggregationError, BarAggregator5m, IncomingBarEvent
from ml_data.prospective_shadow.client import AlpacaStreamRunner
from ml_data.prospective_shadow.config import ShadowDataCredential, ShadowRuntimeConfig, ShadowSafetyError
from ml_data.prospective_shadow.health import FeedHealthMonitor, StreamStatus
from ml_data.prospective_shadow.storage import (
    GIB,
    ShadowStorageWriter,
    StorageCircuitBreaker,
    StorageConflictError,
    StorageLockError,
    StorageReserveBreachError,
    _get_root_rlock,
    reset_process_storage_accounting_for_root,
)
from ml_data.us.config import USCalendar, session_rules_fingerprint
from ml_data.us.exceptions import USCalendarError


def _bar_1m(sym: str, t0: datetime, o: str, h: str, l: str, c: str, v: str = "100") -> IncomingBarEvent:
    return IncomingBarEvent.from_alpaca_ws_dict(
        {"T": "b", "S": sym, "t": t0.isoformat().replace("+00:00", "Z"), "o": o, "h": h, "l": l, "c": c, "v": v},
        feed_identity=FEED_TEST,
        received_timestamp_utc=t0 + timedelta(seconds=1),
    )


def test_f02_shared_lock_concurrent_reserve_and_lock_release(tmp_path):
    """R2-03A / F-02B: Eight independent instances behind threading.Barrier(8) cannot bypass shared 30 GiB reserve."""
    root = tmp_path / "conc_root"
    reset_process_storage_accounting_for_root(root)
    budget = (30 * GIB) + 500
    breakers = [StorageCircuitBreaker(root, free_bytes_fn=lambda _: budget) for _ in range(8)]
    expected_lock = _get_root_rlock(root.resolve())
    for b in breakers:
        assert b._thread_lock is expected_lock
    writers = [ShadowStorageWriter(root, circuit_breaker=b) for b in breakers]

    barrier = threading.Barrier(8)
    stat_lock = threading.Lock()
    outcomes: List[int] = []
    errors: List[str] = []
    unexpected: List[BaseException] = []

    def _run_write(writer_obj: ShadowStorageWriter, idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            res = writer_obj.append_jsonl_record("race.jsonl", {"idx": idx, "pad": "x" * 240})
            with stat_lock:
                outcomes.append(int(res["bytes_appended"]))
        except StorageReserveBreachError:
            with stat_lock:
                errors.append("StorageReserveBreachError")
        except BaseException as exc:  # pragma: no cover - defensive capture
            with stat_lock:
                unexpected.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_run_write, writers[i], i) for i in range(8)]
        for f in futures:
            f.result()

    # Strictly 1 writer (~319 B) fits in 500 B headroom; 7 fail closed BEFORE write -> zero reserve breach!
    assert unexpected == []
    assert len(outcomes) == 1
    assert len(errors) == 7
    actual_bytes = (root / "race.jsonl").stat().st_size
    assert actual_bytes == outcomes[0] <= 500
    assert breakers[0].current_ledger_snapshot()["active_temp_reserved_bytes"] == 0
    assert breakers[0].current_ledger_snapshot()["effective_free_bytes"] == budget - actual_bytes

    # Every independent writer's lock re-acquires cleanly, including after forced exception
    with pytest.raises(RuntimeError):
        with writers[0].acquire_exclusive_process_lock():
            raise RuntimeError("boom")
    for w in writers:
        with w.acquire_exclusive_process_lock():
            assert True


def test_f02_os_multiprocess_exclusive_lock(tmp_path):
    """F-02B: Separate OS process cannot acquire concurrent exclusive writer lock on same root."""
    root = tmp_path / "proc_lock_root"
    reset_process_storage_accounting_for_root(root)
    writer = ShadowStorageWriter(root, circuit_breaker=StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB))

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    child_code = (
        "import sys\n"
        "from ml_data.prospective_shadow.storage import GIB, ShadowStorageWriter, StorageCircuitBreaker, StorageLockError\n"
        f"r = {repr(str(root))}\n"
        "w = ShadowStorageWriter(r, circuit_breaker=StorageCircuitBreaker(r, free_bytes_fn=lambda _: 45 * GIB))\n"
        "try:\n"
        "    with w.acquire_exclusive_process_lock():\n"
        "        print('LOCK_ACQUIRED')\n"
        "except StorageLockError:\n"
        "    print('LOCK_REJECTED')\n"
        "    sys.exit(42)\n"
    )

    with writer.acquire_exclusive_process_lock():
        proc = subprocess.run(
            [sys.executable, "-"],
            input=child_code,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 42
        assert "LOCK_REJECTED" in proc.stdout

    # After parent releases lock, child succeeds cleanly
    proc2 = subprocess.run(
        [sys.executable, "-"],
        input=child_code,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc2.returncode == 0
    assert "LOCK_ACQUIRED" in proc2.stdout


def test_f02_monthly_parquet_merge_dedup_conflict_and_interrupted_retry(tmp_path):
    """F-02C: Sequential monthly merge preserves history, dedups, fails closed on conflict, and survives interruption."""
    root = tmp_path / "merge_root"
    reset_process_storage_accounting_for_root(root)
    breaker = StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB)
    writer = ShadowStorageWriter(root, circuit_breaker=breaker)

    # Batch 1 (2 bars)
    agg1 = BarAggregator5m()
    t1 = datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc)
    agg1.ingest_event(_bar_1m("AAPL", t1, "190", "191", "189", "190.5"))
    agg1.ingest_event(_bar_1m("MSFT", t1, "420", "421", "419", "420.5"))
    b1 = agg1.flush_all_remaining()
    r1 = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b1)
    assert r1["row_count"] == 2

    # Idempotent exact duplicate re-write -> still 2 rows
    r_dup = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b1)
    assert r_dup["row_count"] == 2
    assert r_dup["duplicates_skipped"] == 2

    # Batch 2 (different timestamp) -> merged to 3 rows sorted deterministically
    agg2 = BarAggregator5m()
    t2 = datetime(2026, 6, 16, 13, 30, tzinfo=timezone.utc)
    agg2.ingest_event(_bar_1m("AAPL", t2, "192", "193", "191", "192.5"))
    b2 = agg2.flush_all_remaining()
    r2 = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b2)
    assert r2["row_count"] == 3
    tbl = pq.read_table(r2["partition_path"])
    assert tbl.num_rows == 3
    assert tbl["symbol"].to_pylist() == ["AAPL", "AAPL", "MSFT"]

    # Conflicting observation for same (symbol, timestamp_start_utc, feed_identity) MUST fail closed
    agg_bad = BarAggregator5m()
    agg_bad.ingest_event(_bar_1m("AAPL", t1, "190", "200", "189", "199.99"))
    with pytest.raises(StorageConflictError):
        writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=agg_bad.flush_all_remaining())
    assert pq.read_table(r2["partition_path"]).num_rows == 3

    # Interrupted write BEFORE os.replace preserves previous valid monthly file & leaves unique .tmp; retry succeeds
    seen_tmp = []
    agg3 = BarAggregator5m()
    t3 = datetime(2026, 6, 17, 13, 30, tzinfo=timezone.utc)
    agg3.ingest_event(_bar_1m("NVDA", t3, "130", "131", "129", "130.5"))
    b3 = agg3.flush_all_remaining()

    def _abort_before_replace(tmp_p: pathlib.Path, target_p: pathlib.Path) -> None:
        seen_tmp.append(tmp_p.name)
        assert tmp_p.name.startswith(".bars_5m_2026-06.parquet.") and tmp_p.name.endswith(".tmp")
        raise RuntimeError("simulated power loss")

    with pytest.raises(RuntimeError, match="simulated power loss"):
        writer.write_monthly_bars_parquet(
            year_month="2026-06", feed_subdir="bars_iex_5m", bars=b3, before_replace_hook=_abort_before_replace
        )
    # Previous valid file still intact (3 rows), and orphaned .tmp exists
    assert pq.read_table(r2["partition_path"]).num_rows == 3
    assert any((root / "bars_iex_5m" / "2026-06").glob("*.tmp"))

    # Peak temporary disk check enforces reserve for tmp size even before os.replace
    tight_root = tmp_path / "peak_tmp_root"
    reset_process_storage_accounting_for_root(tight_root)
    # Parquet schema footer + 2 rows is ~8.2 KiB -> give 20 KiB headroom for first write, then drop free space for 2nd merge peak check
    free_state = {"val": (30 * GIB) + 20000}
    tight_writer = ShadowStorageWriter(
        tight_root,
        circuit_breaker=StorageCircuitBreaker(tight_root, free_bytes_fn=lambda _: free_state["val"]),
    )
    tight_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b1)
    free_state["val"] = (30 * GIB) + 4000  # Sufficient for ~100 B net delta, insufficient for full ~8.2 KiB merged .tmp peak!
    with pytest.raises(StorageReserveBreachError):
        tight_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b2)

    # Retry cleanup + deterministic retry on merge_root
    writer.cleanup_stale_temp_files(max_age_seconds=-1, now_epoch=time.time() + 10)
    r3 = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b3)
    assert r3["row_count"] == 4


class _MockMsg:
    def __init__(self, msg_type: Any, data: Any = None) -> None:
        self.type = msg_type
        self.data = data


class _MockWS:
    def __init__(self, frames: List[Any], *, on_close_cb=None) -> None:
        self._frames = list(frames)
        self.sent: List[Any] = []
        self.closed = False
        self._on_close_cb = on_close_cb

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()
        return False

    async def send_json(self, payload: Any) -> None:
        self.sent.append(payload)

    async def receive(self) -> Any:
        if not self._frames:
            return _MockMsg(aiohttp.WSMsgType.CLOSE)
        nxt = self._frames.pop(0)
        if callable(nxt):
            return await nxt()
        return nxt

    async def close(self) -> None:
        self.closed = True
        if self._on_close_cb:
            self._on_close_cb()


def test_f03_continuous_lifecycle_watermark_reconnect_406_auth_and_cancel(tmp_path):
    """F-03: Full offline continuous runner test via injected fake WS, clock, sleep, & storage."""
    root = tmp_path / "lifecycle_root"
    reset_process_storage_accounting_for_root(root)
    writer = ShadowStorageWriter(root, circuit_breaker=StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB))

    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    cred = ShadowDataCredential(key_id="PKSMOKE", secret_key="SECRET", source="test")

    # Scenario 1: Auth failure stops immediately without retry loop
    runner_auth = AlpacaStreamRunner(runtime_config=cfg)
    ws_auth = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"error","code":401,"msg":"not authenticated"}]'),
        ]
    )
    rep_auth = asyncio.run(
        runner_auth.run_session_async(
            ws_factory=lambda _: ws_auth,
            credential=cred,
            max_reconnect_attempts=5,
        )
    )
    assert rep_auth.halted_reason == "AUTH_FAILED_401"
    assert rep_auth.reconnect_count == 0
    assert rep_auth.final_health_status == StreamStatus.AUTH_FAILED

    # Scenario 2: Connect -> auth -> sub -> 406 cooloff reconnect -> 5 complete 1m numeric frames -> watermark flush -> partial bar -> clean shutdown
    clock_state = {"now": datetime(2026, 6, 15, 13, 30, 1, tzinfo=timezone.utc)}
    sleeps: List[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    session1 = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"error","code":406,"msg":"connection limit exceeded"}]'),
        ]
    )

    # 5 complete 1m bars in [13:30, 13:35) + 1 partial 1m bar at 13:35
    five_frames = []
    for i in range(5):
        ts = datetime(2026, 6, 15, 13, 30 + i, 0, tzinfo=timezone.utc)
        five_frames.append(
            _MockMsg(
                aiohttp.WSMsgType.TEXT,
                json.dumps(
                    [{"T": "b", "S": "FAKEPACA", "o": 130.5 + i, "h": 132 + i, "l": 130 + i, "c": 131.25 + i, "v": 100, "t": ts.isoformat().replace("+00:00", "Z"), "n": 5, "vw": 131.0}]
                ),
            )
        )

    stop_ev = asyncio.Event()

    async def _advance_past_watermark_and_stop():
        clock_state["now"] = datetime(2026, 6, 15, 13, 35, 5, tzinfo=timezone.utc)
        # Ingest one partial bar in next bucket [13:35, 13:40) after watermark closes 13:30..13:35
        return _MockMsg(
            aiohttp.WSMsgType.TEXT,
            '[{"T":"b","S":"FAKEPACA","o":140.1,"h":141,"l":140,"c":140.5,"v":50,"t":"2026-06-15T13:35:00Z","n":2,"vw":140.2}]',
        )

    async def _trigger_stop():
        stop_ev.set()
        return _MockMsg(aiohttp.WSMsgType.CLOSE)

    session2 = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
            *five_frames,
            _advance_past_watermark_and_stop,
            _trigger_stop,
        ]
    )
    sessions = [session1, session2]
    runner = AlpacaStreamRunner(runtime_config=cfg)
    rep = asyncio.run(
        runner.run_session_async(
            ws_factory=lambda _: sessions.pop(0),
            credential=cred,
            storage_writer=writer,
            clock_fn=lambda: clock_state["now"],
            sleep_fn=_fake_sleep,
            max_reconnect_attempts=2,
            flush_incomplete_on_shutdown=False,
            stop_event=stop_ev,
        )
    )
    assert rep.connected_sessions == 2
    assert rep.reconnect_count == 1
    assert len(sleeps) == 1 and sleeps[0] >= 10.0  # 406 mandatory cooloff
    assert rep.bars_decoded == 6
    assert rep.closed_ready_bars_count == 1
    assert rep.flushed_storage_batches == 1
    assert len(rep.incomplete_bars_on_shutdown) == 1
    assert rep.incomplete_bars_on_shutdown[0].quality_state == "INCOMPLETE_MISSING_SUB_BARS"
    # Confirm ONLY 1 complete 5m bar was persisted (partial shutdown bar NOT misclassified as complete!)
    pq_path = root / "bars_test_5m" / "2026-06" / "bars_5m_2026-06.parquet"
    tbl = pq.read_table(pq_path)
    assert tbl.num_rows == 1
    assert tbl["quality_state"].to_pylist() == ["COMPLETE_5M"]
    assert session1.closed and session2.closed

    # Scenario 3: Cancellation shuts down WS cleanly and releases runner/storage locks
    async def _run_cancel():
        waiter_ev = asyncio.Event()

        async def _block_forever():
            await waiter_ev.wait()

        ws_block = _MockWS([_MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'), _block_forever])
        cancel_runner = AlpacaStreamRunner(runtime_config=cfg)
        task = asyncio.create_task(
            cancel_runner.run_session_async(ws_factory=lambda _: ws_block, credential=cred, storage_writer=writer)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ws_block.closed is True

    asyncio.run(_run_cancel())
    # Re-acquiring lock immediately proves cancellation cleaned up locks cleanly!
    with writer.acquire_exclusive_process_lock():
        assert True


def test_r2_01_monthly_partition_integrity_and_zero_fs_mutation(tmp_path):
    """R2-01: Enforce calendar-valid YYYY-MM, aware UTC normalization, and zero FS mutation on invalid input."""
    valid_root = tmp_path / "valid_r201"
    reset_process_storage_accounting_for_root(valid_root)
    writer = ShadowStorageWriter(valid_root, circuit_breaker=StorageCircuitBreaker(valid_root, free_bytes_fn=lambda _: 45 * GIB))

    agg = BarAggregator5m()
    t_aapl = datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc)
    t_msft = datetime(2026, 6, 30, 19, 55, tzinfo=timezone.utc)
    agg.ingest_event(_bar_1m("AAPL", t_aapl, "190", "191", "189", "190.5"))
    agg.ingest_event(_bar_1m("MSFT", t_msft, "420", "421", "419", "420.5"))
    bars_june = agg.flush_all_remaining()
    res = writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=bars_june)
    assert res["row_count"] == 2

    # Clean non-existent root MUST have zero files/locks/dirs after every rejection
    clean_root = tmp_path / "clean_r201_uncreated"
    reset_process_storage_accounting_for_root(clean_root)
    clean_writer = ShadowStorageWriter(
        clean_root, circuit_breaker=StorageCircuitBreaker(clean_root, free_bytes_fn=lambda _: 45 * GIB)
    )

    # Empty batch -> ValueError, zero FS mutation
    with pytest.raises(ValueError, match="empty"):
        clean_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=[])
    assert not clean_root.exists()

    # Invalid calendar year_month strings -> ShadowSafetyError, zero FS mutation
    for bad_ym in ("2026-00", "2026-13", "2026-6", "", "2026/06", "abcd-06"):
        with pytest.raises(ShadowSafetyError):
            clean_writer.write_monthly_bars_parquet(year_month=bad_ym, feed_subdir="bars_iex_5m", bars=bars_june)
        assert not clean_root.exists()

    # Previous-month and next-month mismatch -> ShadowSafetyError, zero FS mutation
    agg_prev = BarAggregator5m()
    agg_prev.ingest_event(_bar_1m("AAPL", datetime(2026, 5, 29, 19, 55, tzinfo=timezone.utc), "188", "189", "187", "188.5"))
    prev_bar = agg_prev.flush_all_remaining()
    with pytest.raises(ShadowSafetyError, match="Monthly partition mismatch"):
        clean_writer.write_monthly_bars_parquet(
            year_month="2026-06", feed_subdir="bars_iex_5m", bars=bars_june + prev_bar
        )
    assert not clean_root.exists()

    agg_next = BarAggregator5m(regular_session_only=False)
    agg_next.ingest_event(_bar_1m("AAPL", datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc), "195", "196", "194", "195.5"))
    next_bar = agg_next.flush_all_remaining()
    with pytest.raises(ShadowSafetyError, match="Monthly partition mismatch"):
        clean_writer.write_monthly_bars_parquet(
            year_month="2026-06", feed_subdir="bars_iex_5m", bars=bars_june + next_bar
        )
    assert not clean_root.exists()

    # Naive timestamp rejected with zero FS mutation
    from dataclasses import replace

    naive_bar = replace(bars_june[0], timestamp_start_utc=datetime(2026, 6, 15, 13, 30))
    with pytest.raises(ShadowSafetyError, match="timezone-aware"):
        clean_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=[naive_bar])
    assert not clean_root.exists()

    # Non-UTC offset crossing UTC month boundary MUST normalize to UTC:
    # 2026-06-30T20:00:00-04:00 == 2026-07-01T00:00:00Z -> belongs strictly to 2026-07, rejected in 2026-06!
    edt_offset = timezone(timedelta(hours=-4))
    boundary_july_utc = replace(bars_june[0], timestamp_start_utc=datetime(2026, 6, 30, 20, 0, tzinfo=edt_offset))
    with pytest.raises(ShadowSafetyError, match="2026-07"):
        clean_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=[boundary_july_utc])
    assert not clean_root.exists()
    res_july = clean_writer.write_monthly_bars_parquet(year_month="2026-07", feed_subdir="bars_iex_5m", bars=[boundary_july_utc])
    assert res_july["row_count"] == 1

    # 2026-07-01T01:55:00+02:00 == 2026-06-30T23:55:00Z -> belongs strictly to 2026-06!
    cest_offset = timezone(timedelta(hours=2))
    boundary_june_utc = replace(bars_june[0], timestamp_start_utc=datetime(2026, 7, 1, 1, 55, tzinfo=cest_offset))
    res_june = clean_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=[boundary_june_utc])
    assert res_june["row_count"] == 1


def test_r2_02_disk_reservation_ledger_and_reconciliation(tmp_path, monkeypatch):
    """R2-02: Verify peak temp reservation vs net committed debt across growth, shrink, repeat, failure, retry, & real disk."""
    # Numerical Scenarios 1–5 on static mock (raw_free = 30 GiB + 25,000 B headroom)
    root = tmp_path / "ledger_root"
    reset_process_storage_accounting_for_root(root)
    headroom = 25_000
    budget = (30 * GIB) + headroom
    breaker = StorageCircuitBreaker(root, free_bytes_fn=lambda _: budget)
    writer = ShadowStorageWriter(root, circuit_breaker=breaker)
    target = writer._resolve_contained_path("bars_iex_5m/2026-06/bars_5m_2026-06.parquet")

    # 1. New file creation (0 -> 10,000 B): peak 10,000, committed 10,000
    with writer._critical_write_guard():
        writer._atomic_write_bytes_locked(target, b"A" * 10_000, peak_temp_bytes=10_000, net_output_delta=10_000)
    snap1 = breaker.current_ledger_snapshot()
    assert snap1["active_temp_reserved_bytes"] == 0
    assert snap1["committed_debt_bytes"] == 10_000
    assert snap1["effective_free_bytes"] == budget - 10_000

    # 2. Repeated identical writes (10,000 -> 10,000 B x 25 times): ZERO artificial debt growth!
    for _ in range(25):
        with writer._critical_write_guard():
            writer._atomic_write_bytes_locked(target, b"B" * 10_000, peak_temp_bytes=10_000, net_output_delta=0)
    snap_rep = breaker.current_ledger_snapshot()
    assert snap_rep["committed_debt_bytes"] == 10_000
    assert snap_rep["effective_free_bytes"] == budget - 10_000

    # 3. Larger replacement checks FULL temp peak (16,000 > remaining 15,000 fails closed) then smaller growth succeeds
    with pytest.raises(StorageReserveBreachError):
        with writer._critical_write_guard():
            writer._atomic_write_bytes_locked(target, b"C" * 16_000, peak_temp_bytes=16_000, net_output_delta=6_000)
    # 10,000 -> 14,000 succeeds cleanly (remaining 15,000 >= 14,000 peak), permanent debt grows only by +4,000 -> 14,000!
    with writer._critical_write_guard():
        writer._atomic_write_bytes_locked(target, b"C" * 14_000, peak_temp_bytes=14_000, net_output_delta=4_000)
    snap_grow = breaker.current_ledger_snapshot()
    assert snap_grow["committed_debt_bytes"] == 14_000
    assert snap_grow["effective_free_bytes"] == budget - 14_000

    # 4. Smaller replacement (14,000 -> 6,000 B): reclaims 8,000 committed debt!
    with writer._critical_write_guard():
        writer._atomic_write_bytes_locked(target, b"D" * 6_000, peak_temp_bytes=6_000, net_output_delta=-8_000)
    snap_shrink = breaker.current_ledger_snapshot()
    assert snap_shrink["committed_debt_bytes"] == 6_000
    assert snap_shrink["effective_free_bytes"] == budget - 6_000

    # 5a. Failed os.replace releases temp reservation, unlinks .tmp, keeps valid 6,000 B file, leaves zero stale debt
    real_replace = os.replace

    def _boom_replace(src, dst):
        # Verify active temp reservation held while staging exists before failure
        assert breaker.current_ledger_snapshot()["active_temp_reserved_bytes"] == 9_000
        raise OSError("disk IO fail on replace")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError, match="disk IO fail"):
        with writer._critical_write_guard():
            writer._atomic_write_bytes_locked(target, b"E" * 9_000, peak_temp_bytes=9_000, net_output_delta=3_000)
    monkeypatch.setattr(os, "replace", real_replace)

    assert len(target.read_bytes()) == 6_000
    assert not list(target.parent.glob("*.tmp"))
    snap_fail = breaker.current_ledger_snapshot()
    assert snap_fail["active_temp_reserved_bytes"] == 0
    assert snap_fail["committed_debt_bytes"] == 6_000

    # Deterministic retry succeeds with zero stale debt
    with writer._critical_write_guard():
        writer._atomic_write_bytes_locked(target, b"E" * 9_000, peak_temp_bytes=9_000, net_output_delta=3_000)
    assert breaker.current_ledger_snapshot()["committed_debt_bytes"] == 9_000

    # 5b. Crash-hook orphan + cleanup_stale_temp_files reconciles committed debt down cleanly
    def _crash_hook(tmp_p: pathlib.Path, _target_p: pathlib.Path) -> None:
        assert tmp_p.exists()
        raise RuntimeError("simulated power outage")

    with pytest.raises(RuntimeError, match="simulated power outage"):
        with writer._critical_write_guard():
            writer._atomic_write_bytes_locked(
                target, b"F" * 10_000, peak_temp_bytes=10_000, net_output_delta=1_000, before_replace_hook=_crash_hook
            )
    snap_orphan = breaker.current_ledger_snapshot()
    assert snap_orphan["active_temp_reserved_bytes"] == 0
    assert snap_orphan["committed_debt_bytes"] == 19_000  # 9,000 valid + 10,000 orphan .tmp
    removed = writer.cleanup_stale_temp_files(max_age_seconds=-1, now_epoch=time.time() + 10)
    assert len(removed) == 1
    assert breaker.current_ledger_snapshot()["committed_debt_bytes"] == 9_000

    # Real Parquet repeated same-size writes preserve checksum-only growth cleanly (no Parquet N * size inflation)
    pq_root = tmp_path / "pq_repeat_root"
    reset_process_storage_accounting_for_root(pq_root)
    pq_budget = (30 * GIB) + 30_000
    pq_breaker = StorageCircuitBreaker(pq_root, free_bytes_fn=lambda _: pq_budget)
    pq_writer = ShadowStorageWriter(pq_root, circuit_breaker=pq_breaker)
    agg = BarAggregator5m()
    agg.ingest_event(_bar_1m("AAPL", datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc), "190", "191", "189", "190.5"))
    b_single = agg.flush_all_remaining()
    for _ in range(20):
        pq_writer.write_monthly_bars_parquet(year_month="2026-06", feed_subdir="bars_iex_5m", bars=b_single)
    # 20 identical rewrites would have cost ~160 KiB under old bug and breached 30,000 B headroom!
    assert pq_breaker.current_ledger_snapshot()["committed_debt_bytes"] < 20_000

    # Real filesystem reconciliation check (if E: currently has >= 30 GiB free)
    if shutil.disk_usage(tmp_path).free >= (30 * GIB) + 1_048_576:
        real_root = tmp_path / "real_os_disk"
        reset_process_storage_accounting_for_root(real_root)
        real_breaker = StorageCircuitBreaker(real_root)
        real_writer = ShadowStorageWriter(real_root, circuit_breaker=real_breaker)
        real_target = real_writer._resolve_contained_path("real_test.bin")
        with real_writer._critical_write_guard():
            real_writer._atomic_write_bytes_locked(real_target, b"R" * 16_384)
            real_writer._atomic_write_bytes_locked(real_target, b"S" * 16_384)
        assert real_breaker.current_ledger_snapshot()["active_temp_reserved_bytes"] == 0


def test_r2_03b_verified_us_calendar_coverage_and_client_startup_gate(tmp_path):
    """R2-03B: Enforce XNAS/XNYS verified repo calendars, DST/holidays/early closes, fingerprints, and pre-connect gate."""
    # 1. Verified 2026 normal session + reproducible fingerprint + full holiday/early close/DST checks
    agg = BarAggregator5m(regular_session_only=True)
    prov_xnas = agg.calendar_provenance("XNAS", date(2026, 6, 15))
    prov_xnys = agg.calendar_provenance("XNYS", date(2026, 6, 15))
    assert prov_xnas["calendar_id"] == "XNAS" and prov_xnas["calendar_verification_status"] == "VERIFIED_OFFICIAL"
    assert prov_xnys["calendar_id"] == "XNYS" and prov_xnys["calendar_verification_status"] == "VERIFIED_OFFICIAL"
    assert prov_xnas["calendar_fingerprint_sha256"] == session_rules_fingerprint(agg.binding_for_exchange("XNAS").calendar)

    # Normal 2026-06-15 EDT trading session emits bar with verified provenance metadata
    for i in range(5):
        res = agg.ingest_event(
            _bar_1m("AAPL", datetime(2026, 6, 15, 13, 30 + i, tzinfo=timezone.utc), "190", "191", "189", "190.5")
        )
        assert res["status"] == "ACCEPTED"
    emitted = agg.flush_all_remaining()
    assert len(emitted) == 1
    meta = json.loads(emitted[0].provenance_metadata_json)
    assert meta["calendar_id"] == "XNAS"
    assert meta["calendar_verification_status"] == "VERIFIED_OFFICIAL"
    assert meta["calendar_fingerprint_sha256"] == prov_xnas["calendar_fingerprint_sha256"]

    # Full market holidays (Thanksgiving 2026-11-26 & Christmas 2026-12-25) NEVER produce regular candles
    for hol_dt in (datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc), datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)):
        assert agg.classify_session_ny(hol_dt, exchange="XNAS")[1] == "CLOSED"
        hol_res = agg.ingest_event(_bar_1m("JPM", hol_dt, "200", "201", "199", "200.5"))
        assert hol_res["status"] == "OUT_OF_REGULAR_SESSION"
        assert hol_res["session_classification"] == "HOLIDAY"
    assert len(agg.flush_all_remaining()) == 0

    # Early close 2026-11-27 (13:00 EST = 18:00 UTC): 17:55 UTC is REGULAR; 18:00 UTC is POST_MARKET and ignored!
    assert agg.classify_session_ny(datetime(2026, 11, 27, 17, 55, tzinfo=timezone.utc), exchange="XNYS")[1] == "REGULAR"
    assert agg.classify_session_ny(datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc), exchange="XNYS")[1] == "POST_MARKET"
    early_post = agg.ingest_event(_bar_1m("JPM", datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc), "200", "201", "199", "200.5"))
    assert early_post["status"] == "OUT_OF_REGULAR_SESSION"
    assert early_post["session_classification"] == "POST_MARKET"

    # DST transitions: Spring Forward Mon 2026-03-09 (EDT UTC-4) & Fall Back Mon 2026-11-02 (EST UTC-5)
    assert agg.classify_session_ny(datetime(2026, 3, 9, 13, 25, tzinfo=timezone.utc), exchange="XNAS")[1] == "PRE_MARKET"
    assert agg.classify_session_ny(datetime(2026, 3, 9, 13, 30, tzinfo=timezone.utc), exchange="XNAS")[1] == "REGULAR"
    assert agg.classify_session_ny(datetime(2026, 11, 2, 13, 30, tzinfo=timezone.utc), exchange="XNAS")[1] == "PRE_MARKET"
    assert agg.classify_session_ny(datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc), exchange="XNAS")[1] == "REGULAR"
    assert agg.classify_session_ny(datetime(2026, 11, 2, 20, 55, tzinfo=timezone.utc), exchange="XNAS")[1] == "REGULAR"
    assert agg.classify_session_ny(datetime(2026, 11, 2, 21, 0, tzinfo=timezone.utc), exchange="XNAS")[1] == "POST_MARKET"

    # 2. Fail-closed missing, unverified, partially-verified, expired-year, & XNAS/XNYS mismatch cases
    with pytest.raises(BarAggregationError, match="cannot be empty"):
        BarAggregator5m(calendars_by_exchange={})

    with pytest.raises(USCalendarError, match="verified_years is empty"):
        BarAggregator5m(calendar=USCalendar())

    partial_xnas_2027 = USEquityCalendarAdapter(calendar_id="XNAS", effective_year=2027)
    assert partial_xnas_2027.metadata.verification_status == "PARTIALLY_VERIFIED"
    with pytest.raises(USCalendarError, match="PARTIALLY_VERIFIED"):
        BarAggregator5m(calendars_by_exchange={"XNAS": partial_xnas_2027})

    verified_xnys_2026 = USEquityCalendarAdapter(calendar_id="XNYS", effective_year=2026)
    with pytest.raises(BarAggregationError, match="mismatch"):
        BarAggregator5m(calendars_by_exchange={"XNAS": verified_xnys_2026})

    # XNAS 2027 is PARTIALLY_VERIFIED in repo verified_schedules -> default aggregator refuses 2027-01-04 for XNAS/FAKEPACA!
    with pytest.raises(USCalendarError, match="PARTIALLY_VERIFIED"):
        agg.assert_live_startup_coverage(datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc), symbols=("AAPL",))
    with pytest.raises(USCalendarError, match="PARTIALLY_VERIFIED"):
        agg.ingest_event(_bar_1m("AAPL", datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc), "190", "191", "189", "190.5"))
    # XNYS 2029 has no coverage -> refuses 2029
    with pytest.raises(USCalendarError, match="2029"):
        agg.assert_live_startup_coverage(datetime(2029, 1, 2, 14, 30, tzinfo=timezone.utc), exchanges=("XNYS",))

    # 3. AlpacaStreamRunner.run_session_async() mandatory pre-connect refusal tests
    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    cred = ShadowDataCredential(key_id="PKSMOKE", secret_key="SECRET", source="test")

    class _SpyWSFactory:
        def __init__(self, frames):
            self.connect_calls = 0
            self.ws = _MockWS(frames)

        def __call__(self, _url: str):
            self.connect_calls += 1
            return self.ws

    # (a) Verified 2026 startup coverage proceeds cleanly to ws_factory
    spy_ok = _SpyWSFactory(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
        ]
    )
    rep_ok = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg).run_session_async(
            ws_factory=spy_ok,
            credential=cred,
            clock_fn=lambda: datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc),
            max_frames=3,
        )
    )
    assert spy_ok.connect_calls == 1
    assert rep_ok.authenticated is True and rep_ok.subscribed is True

    # (b) Partial 2027 XNAS coverage refuses BEFORE ws_factory (0 connect, 0 auth, 0 sub!)
    spy_partial = _SpyWSFactory([])
    runner_partial = AlpacaStreamRunner(runtime_config=cfg)
    rep_partial = asyncio.run(
        runner_partial.run_session_async(
            ws_factory=spy_partial,
            credential=cred,
            clock_fn=lambda: datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc),
        )
    )
    assert rep_partial.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert spy_partial.connect_calls == 0
    assert len(spy_partial.ws.sent) == 0
    assert any(ev.event_kind == "CALENDAR_COVERAGE_BLOCKED" for ev in runner_partial.health.events)

    # (c) Missing XNAS calendar (XNYS-only adapter) refuses BEFORE ws_factory (0 connect, 0 auth, 0 sub!)
    spy_missing = _SpyWSFactory([])
    agg_xnys_only = BarAggregator5m(calendars_by_exchange={"XNYS": verified_xnys_2026})
    rep_missing = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg, aggregator=agg_xnys_only).run_session_async(
            ws_factory=spy_missing,
            credential=cred,
            clock_fn=lambda: datetime(2026, 6, 15, 13, 30, tzinfo=timezone.utc),
        )
    )
    assert rep_missing.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert spy_missing.connect_calls == 0
    assert len(spy_missing.ws.sent) == 0

    # (d) Live IEX default-deny remains unconditionally blocked
    from ml_data.prospective_shadow import FEED_IEX, IEX_WS_URL
    from ml_data.prospective_shadow.config import ShadowActivationBlockedError

    with pytest.raises(ShadowActivationBlockedError):
        ShadowRuntimeConfig(feed=FEED_IEX, ws_url=IEX_WS_URL, symbols=("AAPL",), live_ingestion_enabled=True)


def test_r3_01_calendar_year_boundary_reconnect_periodic_and_bar_enforcement(tmp_path):
    """R3-01 (Tests A-G): Enforce verified calendar across initial connect, reconnects, periodic ticks, bars, & flushes."""
    from ml_data.prospective_shadow.client import _ACTIVE_RUNNER_ROOTS

    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    cred = ShadowDataCredential(key_id="PKSMOKE", secret_key="SECRET", source="test")

    class _CountingWSFactory:
        def __init__(self, sessions: List[_MockWS]) -> None:
            self._sessions = list(sessions)
            self.connect_calls = 0
            self.created: List[_MockWS] = []

        def __call__(self, _url: str) -> _MockWS:
            self.connect_calls += 1
            ws_obj = self._sessions.pop(0)
            self.created.append(ws_obj)
            return ws_obj

        @property
        def auth_attempts(self) -> int:
            return sum(1 for ws_obj in self.created for p in ws_obj.sent if isinstance(p, dict) and p.get("action") == "auth")

        @property
        def subscribe_attempts(self) -> int:
            return sum(1 for ws_obj in self.created for p in ws_obj.sent if isinstance(p, dict) and p.get("action") == "subscribe")

    class _CountingWriter(ShadowStorageWriter):
        def __init__(self, root: pathlib.Path) -> None:
            reset_process_storage_accounting_for_root(root)
            super().__init__(root, circuit_breaker=StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB))
            self.parquet_write_calls = 0

        def write_monthly_bars_parquet(self, **kwargs):
            self.parquet_write_calls += 1
            return super().write_monthly_bars_parquet(**kwargs)

    # Test A: Valid Dec 31, 2026 XNAS startup allowed; Jan 1, 2027 NOT assumed verified
    agg_a = BarAggregator5m()
    with pytest.raises(USCalendarError, match="PARTIALLY_VERIFIED"):
        agg_a.assert_live_startup_coverage(datetime(2027, 1, 1, 14, 30, tzinfo=timezone.utc), symbols=(FAKEPACA_SYMBOL,))
    ws_a = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
        ]
    )
    fac_a = _CountingWSFactory([ws_a])
    w_a = _CountingWriter(tmp_path / "root_a")
    rep_a = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg, aggregator=agg_a).run_session_async(
            ws_factory=fac_a,
            credential=cred,
            storage_writer=w_a,
            clock_fn=lambda: datetime(2026, 12, 31, 19, 30, tzinfo=timezone.utc),
            max_frames=3,
        )
    )
    assert fac_a.connect_calls == 1 and fac_a.auth_attempts == 1 and fac_a.subscribe_attempts == 1
    assert rep_a.authenticated is True and rep_a.subscribed is True
    assert w_a.parquet_write_calls == 0 and rep_a.flushed_storage_batches == 0
    with w_a.acquire_exclusive_process_lock():
        assert w_a._root_key not in _ACTIVE_RUNNER_ROOTS

    # Test B: Reconnect after Dec 31, 2026 -> Jan 4, 2027 transition MUST refuse BEFORE 2nd connect/auth/sub
    clk_b = {"t": datetime(2026, 12, 31, 20, 55, tzinfo=timezone.utc)}

    async def _sleep_cross_2027(_sec: float) -> None:
        clk_b["t"] = datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc)

    ws_b1 = _MockWS([_MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'), _MockMsg(aiohttp.WSMsgType.CLOSE)])
    ws_b2 = _MockWS([_MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]')])
    fac_b = _CountingWSFactory([ws_b1, ws_b2])
    w_b = _CountingWriter(tmp_path / "root_b")
    runner_b = AlpacaStreamRunner(runtime_config=cfg)
    rep_b = asyncio.run(
        runner_b.run_session_async(
            ws_factory=fac_b,
            credential=cred,
            storage_writer=w_b,
            clock_fn=lambda: clk_b["t"],
            sleep_fn=_sleep_cross_2027,
            max_reconnect_attempts=3,
        )
    )
    assert fac_b.connect_calls == 1  # Zero 2nd connection!
    assert fac_b.auth_attempts == 1 and fac_b.subscribe_attempts == 0  # Session 1 only saw connected->CLOSE; 2nd saw 0!
    assert len(ws_b2.sent) == 0
    assert rep_b.bars_decoded == 0 and rep_b.closed_ready_bars_count == 0
    assert w_b.parquet_write_calls == 0 and rep_b.flushed_storage_batches == 0
    assert rep_b.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert w_b._root_key not in _ACTIVE_RUNNER_ROOTS
    with w_b.acquire_exclusive_process_lock():
        assert True

    # Test C: Open WS connection stays idle across Dec 31 -> Jan 4; periodic calendar control halts cleanly
    clk_c = {"t": datetime(2026, 12, 31, 20, 55, tzinfo=timezone.utc)}
    idle_ev = asyncio.Event()

    async def _idle_then_2027():
        await idle_ev.wait()
        return _MockMsg(aiohttp.WSMsgType.CLOSE)

    ws_c = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
            _idle_then_2027,
        ]
    )
    fac_c = _CountingWSFactory([ws_c])
    w_c = _CountingWriter(tmp_path / "root_c")
    runner_c = AlpacaStreamRunner(runtime_config=cfg)

    async def _run_test_c():
        task = asyncio.create_task(
            runner_c.run_session_async(
                ws_factory=fac_c,
                credential=cred,
                storage_writer=w_c,
                clock_fn=lambda: clk_c["t"],
                calendar_recheck_interval_seconds=0.05,
                timeout_seconds=5.0,
            )
        )
        await asyncio.sleep(0.08)
        clk_c["t"] = datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc)
        rep = await task
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        return rep, pending

    rep_c, pending_c = asyncio.run(_run_test_c())
    assert pending_c == []
    assert fac_c.connect_calls == 1 and fac_c.auth_attempts == 1 and fac_c.subscribe_attempts == 1
    assert rep_c.bars_decoded == 0 and rep_c.closed_ready_bars_count == 0
    assert w_c.parquet_write_calls == 0 and rep_c.flushed_storage_batches == 0
    assert rep_c.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert ws_c.closed is True
    with w_c.acquire_exclusive_process_lock():
        assert w_c._root_key not in _ACTIVE_RUNNER_ROOTS

    # Test D: Local clock stays Dec 31, 2026 while incoming bar timestamp is Jan 4, 2027 -> rejected BEFORE aggregator
    ws_d = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
            _MockMsg(
                aiohttp.WSMsgType.TEXT,
                '[{"T":"b","S":"FAKEPACA","o":100,"h":101,"l":99,"c":100.5,"v":10,"t":"2027-01-04T14:30:00Z"}]',
            ),
        ]
    )
    fac_d = _CountingWSFactory([ws_d])
    w_d = _CountingWriter(tmp_path / "root_d")
    agg_d = BarAggregator5m()
    rep_d = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg, aggregator=agg_d).run_session_async(
            ws_factory=fac_d,
            credential=cred,
            storage_writer=w_d,
            clock_fn=lambda: datetime(2026, 12, 31, 20, 55, tzinfo=timezone.utc),
        )
    )
    assert rep_d.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert fac_d.connect_calls == 1 and fac_d.auth_attempts == 1 and fac_d.subscribe_attempts == 1
    assert rep_d.bars_decoded == 0 and len(agg_d._buckets) == 0 and len(agg_d.emitted_bars) == 0
    assert rep_d.closed_ready_bars_count == 0 and w_d.parquet_write_calls == 0 and rep_d.flushed_storage_batches == 0
    with w_d.acquire_exclusive_process_lock():
        assert w_d._root_key not in _ACTIVE_RUNNER_ROOTS

    # Test E: Explicit USCalendarError raised by calendar API halts cleanly (never crashes; unexpected RuntimeError stays visible!)
    class _RaisingAgg(BarAggregator5m):
        def __init__(self, exc_to_raise: BaseException) -> None:
            super().__init__()
            self._exc = exc_to_raise

        def assert_live_startup_coverage(self, startup_utc, *, symbols=None, exchanges=None):
            raise self._exc

    ws_e = _MockWS([])
    fac_e = _CountingWSFactory([ws_e])
    w_e = _CountingWriter(tmp_path / "root_e")
    rep_e = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg, aggregator=_RaisingAgg(USCalendarError("simulated calendar outage"))).run_session_async(
            ws_factory=fac_e,
            credential=cred,
            storage_writer=w_e,
            clock_fn=lambda: datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc),
            max_reconnect_attempts=5,
        )
    )
    assert rep_e.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert rep_e.reconnect_count == 0 and fac_e.connect_calls == 0 and w_e.parquet_write_calls == 0
    with w_e.acquire_exclusive_process_lock():
        assert w_e._root_key not in _ACTIVE_RUNNER_ROOTS

    # Unexpected programming errors MUST NOT be swallowed!
    with pytest.raises(RuntimeError, match="unexpected bug"):
        asyncio.run(
            AlpacaStreamRunner(runtime_config=cfg, aggregator=_RaisingAgg(RuntimeError("unexpected bug"))).run_session_async(
                ws_factory=_CountingWSFactory([]),
                credential=cred,
                clock_fn=lambda: datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc),
            )
        )

    # Test F: Positive control — verified 2027 XNYS calendar allows 2027 execution/ingestion while XNAS 2027 stays blocked
    agg_f = BarAggregator5m()
    runner_f = AlpacaStreamRunner(runtime_config=cfg, aggregator=agg_f)
    prov_xnys_2027 = runner_f._validate_calendar_for_timestamp(
        datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc), symbols=("JPM",)
    )
    assert prov_xnys_2027["XNYS"]["calendar_verification_status"] == "VERIFIED_OFFICIAL"
    for i in range(5):
        agg_f.ingest_event(_bar_1m("JPM", datetime(2027, 1, 4, 14, 30 + i, tzinfo=timezone.utc), "210", "211", "209", "210.5"))
    xnys_bars = agg_f.close_ready_buckets(datetime(2027, 1, 4, 14, 35, 5, tzinfo=timezone.utc))
    assert len(xnys_bars) == 1 and xnys_bars[0].session_identity == "REGULAR"
    w_f = _CountingWriter(tmp_path / "root_f")
    assert runner_f._flush_ready_bars_to_storage(storage_writer=w_f, bars=xnys_bars) == 1
    assert w_f.parquet_write_calls == 1

    # Test G: Incomplete bucket from verified Dec 31, 2026 NOT falsely finalized/stored when clock enters 2027
    clk_g = {"t": datetime(2026, 12, 31, 20, 55, 1, tzinfo=timezone.utc)}

    async def _advance_g_to_2027():
        clk_g["t"] = datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc)
        return _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"subscription","bars":["FAKEPACA"]}]')

    ws_g = _MockWS(
        [
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
            _MockMsg(
                aiohttp.WSMsgType.TEXT,
                '[{"T":"b","S":"FAKEPACA","o":100,"h":101,"l":99,"c":100.5,"v":10,"t":"2026-12-31T20:55:00Z"}]',
            ),
            _advance_g_to_2027,
        ]
    )
    fac_g = _CountingWSFactory([ws_g])
    w_g = _CountingWriter(tmp_path / "root_g")
    agg_g = BarAggregator5m()
    rep_g = asyncio.run(
        AlpacaStreamRunner(runtime_config=cfg, aggregator=agg_g).run_session_async(
            ws_factory=fac_g,
            credential=cred,
            storage_writer=w_g,
            clock_fn=lambda: clk_g["t"],
            flush_incomplete_on_shutdown=True,
        )
    )
    assert rep_g.halted_reason == "CALENDAR_COVERAGE_UNVERIFIED"
    assert rep_g.closed_ready_bars_count == 0
    assert rep_g.flushed_storage_batches == 0 and w_g.parquet_write_calls == 0
    assert len(rep_g.incomplete_bars_on_shutdown) == 1
    assert rep_g.incomplete_bars_on_shutdown[0].quality_state == "INCOMPLETE_STREAM_INTERRUPTED"
    assert not (tmp_path / "root_g" / "bars_test_5m").exists()
    with w_g.acquire_exclusive_process_lock():
        assert w_g._root_key not in _ACTIVE_RUNNER_ROOTS


def test_v314_mandatory_timestamp_regression_matrix_and_state_invariance():
    """V3.14 Section 10: 15-point ET matrix, holidays, early closes, DST, NY date boundary, OOO, & state invariance."""
    from zoneinfo import ZoneInfo

    ny_tz = ZoneInfo("America/New_York")

    def _et_to_utc(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
        return datetime(y, m, d, hh, mm, tzinfo=ny_tz).astimezone(timezone.utc)

    def _snapshot_state(a: BarAggregator5m) -> dict:
        return {
            "buckets": dict(a._buckets),
            "closed_buckets": set(a._closed_buckets),
            "last_minute_ts": dict(a._last_minute_ts),
            "seen_hashes": dict(a._seen_initial_hashes),
            "dup": a.duplicate_events_dropped,
            "ooo": list(a.out_of_order_events),
            "late": list(a.late_revisions),
            "emitted": list(a.emitted_bars),
            "missing": list(a.missing_bars),
        }

    # Normal post-Dec-6-2026 trading day (Mon 2026-12-07 EST = UTC-5) — covers all 15 mandatory points
    agg = BarAggregator5m()  # Defaults to regular_session_only=True
    assert agg.regular_session_only is True

    matrix = [
        # (label, utc_ts, expected_status, expected_cls_or_none)
        ("03:59 ET", _et_to_utc(2026, 12, 7, 3, 59), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("04:00 ET", _et_to_utc(2026, 12, 7, 4, 0), "OUT_OF_REGULAR_SESSION", "PRE_MARKET"),
        ("09:29 ET", _et_to_utc(2026, 12, 7, 9, 29), "OUT_OF_REGULAR_SESSION", "PRE_MARKET"),
        ("09:30 ET", _et_to_utc(2026, 12, 7, 9, 30), "ACCEPTED", None),
        ("09:35 ET", _et_to_utc(2026, 12, 7, 9, 35), "ACCEPTED", None),
        ("15:55 ET", _et_to_utc(2026, 12, 7, 15, 55), "ACCEPTED", None),
        ("15:59 ET", _et_to_utc(2026, 12, 7, 15, 59), "ACCEPTED", None),
        ("16:00 ET", _et_to_utc(2026, 12, 7, 16, 0), "OUT_OF_REGULAR_SESSION", "POST_MARKET"),
        ("19:59 ET", _et_to_utc(2026, 12, 7, 19, 59), "OUT_OF_REGULAR_SESSION", "POST_MARKET"),
        ("20:00 ET", _et_to_utc(2026, 12, 7, 20, 0), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("20:59 ET", _et_to_utc(2026, 12, 7, 20, 59), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("21:00 ET", _et_to_utc(2026, 12, 7, 21, 0), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("23:59 ET", _et_to_utc(2026, 12, 7, 23, 59), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("00:00 ET next", _et_to_utc(2026, 12, 8, 0, 0), "OUT_OF_REGULAR_SESSION", "CLOSED"),
        ("03:55 ET next", _et_to_utc(2026, 12, 8, 3, 55), "OUT_OF_REGULAR_SESSION", "CLOSED"),
    ]
    expected_rejected = 0
    for label, ts_utc, exp_status, exp_cls in matrix:
        before = _snapshot_state(agg)
        disp = agg.ingest_event(
            IncomingBarEvent.from_alpaca_ws_dict(
                {"T": "b", "S": "AAPL", "t": ts_utc.isoformat().replace("+00:00", "Z"), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "100"},
                feed_identity=FEED_IEX,
                received_timestamp_utc=ts_utc + timedelta(seconds=1),
            )
        )
        assert disp["status"] == exp_status, f"{label}: got {disp}"
        if exp_status == "OUT_OF_REGULAR_SESSION":
            expected_rejected += 1
            assert disp["session_classification"] == exp_cls, f"{label}: got {disp}"
            # State invariance guarantee: rejected out-of-session event leaves ALL aggregation state untouched!
            assert _snapshot_state(agg) == before, f"Aggregator state mutated on rejected {label}"
        else:
            assert agg._last_minute_ts["AAPL"] == ts_utc

    assert agg.non_regular_events_ignored == expected_rejected == 11
    assert len(agg.out_of_session_rejections) == 11
    assert len(agg.missing_bars) == 0

    emitted = agg.flush_all_remaining()
    assert len(emitted) == 3  # 09:30, 09:35, 15:55 (with 15:55+15:59 in same final bucket)
    assert all(b.session_identity == "REGULAR" for b in emitted)
    assert all(b.trading_date_ny == date(2026, 12, 7) for b in emitted)
    assert emitted[-1].timestamp_start_utc == _et_to_utc(2026, 12, 7, 15, 55)
    assert emitted[-1].timestamp_end_utc == _et_to_utc(2026, 12, 7, 16, 0)
    assert emitted[-1].observed_sub_bars == 2

    # Holiday, Early Close (12:59 valid vs 13:00 rejected), DST transitions, & NY-date-crossing UTC timestamps
    agg2 = BarAggregator5m()
    # Early close 2026-11-27 (13:00 EST)
    assert agg2.ingest_event(_bar_1m("AAPL", _et_to_utc(2026, 11, 27, 12, 59), "190", "191", "189", "190.5"))["status"] == "ACCEPTED"
    snap_early = _snapshot_state(agg2)
    ec_rej = agg2.ingest_event(_bar_1m("AAPL", _et_to_utc(2026, 11, 27, 13, 0), "190", "191", "189", "190.5"))
    assert ec_rej["status"] == "OUT_OF_REGULAR_SESSION" and ec_rej["session_classification"] == "POST_MARKET"
    assert _snapshot_state(agg2) == snap_early

    # Holiday 2026-12-25 -> HOLIDAY classification, state untouched
    snap_hol = _snapshot_state(agg2)
    hol_rej = agg2.ingest_event(_bar_1m("AAPL", _et_to_utc(2026, 12, 25, 10, 0), "190", "191", "189", "190.5"))
    assert hol_rej["status"] == "OUT_OF_REGULAR_SESSION" and hol_rej["session_classification"] == "HOLIDAY"
    assert _snapshot_state(agg2) == snap_hol

    # DST Spring Forward (2026-03-09, 09:29 EDT rejected, 09:30 EDT accepted) & Fall Back (2026-11-02, 09:29 EST rejected, 09:30 EST accepted)
    assert agg2.ingest_event(_bar_1m("MSFT", _et_to_utc(2026, 3, 9, 9, 29), "400", "401", "399", "400"))["status"] == "OUT_OF_REGULAR_SESSION"
    assert agg2.ingest_event(_bar_1m("MSFT", _et_to_utc(2026, 3, 9, 9, 30), "400", "401", "399", "400"))["status"] == "ACCEPTED"
    assert agg2.ingest_event(_bar_1m("MSFT", _et_to_utc(2026, 11, 2, 9, 29), "400", "401", "399", "400"))["status"] == "OUT_OF_REGULAR_SESSION"
    assert agg2.ingest_event(_bar_1m("MSFT", _et_to_utc(2026, 11, 2, 9, 30), "400", "401", "399", "400"))["status"] == "ACCEPTED"

    # Non-5m-aligned custom close (e.g., 12:58 ET) -> 12:56 ET falls inside [09:30, 12:58) yet 5m bucket [12:55, 13:00) overflows -> OUTSIDE_VERIFIED_SESSION!
    custom_cal = USCalendar(
        early_closes={date(2026, 6, 15): dt_time(12, 58)},
        verified_years=frozenset({2026}),
    )
    agg_overflow = BarAggregator5m(calendar=custom_cal)
    snap_ov = _snapshot_state(agg_overflow)
    ov_res = agg_overflow.ingest_event(_bar_1m("AAPL", _et_to_utc(2026, 6, 15, 12, 56), "190", "191", "189", "190.5"))
    assert ov_res["status"] == "OUT_OF_REGULAR_SESSION" and ov_res["session_classification"] == "OUTSIDE_VERIFIED_SESSION"
    assert _snapshot_state(agg_overflow) == snap_ov

    # Out-of-order in-session rejected cleanly, whereas out-of-session BEFORE _last_minute_ts NEVER creates OOO record!
    agg_ooo = BarAggregator5m()
    assert agg_ooo.ingest_event(_bar_1m("NVDA", _et_to_utc(2026, 12, 7, 9, 32), "130", "131", "129", "130.5"))["status"] == "ACCEPTED"
    snap_pre_oos = _snapshot_state(agg_ooo)
    pre_late = agg_ooo.ingest_event(_bar_1m("NVDA", _et_to_utc(2026, 12, 7, 9, 29), "130", "131", "129", "130.5"))
    assert pre_late["status"] == "OUT_OF_REGULAR_SESSION"
    assert _snapshot_state(agg_ooo) == snap_pre_oos
    ooo_in_rth = agg_ooo.ingest_event(_bar_1m("NVDA", _et_to_utc(2026, 12, 7, 9, 31), "130", "131", "129", "130.5"))
    assert ooo_in_rth["status"] == "OUT_OF_ORDER_REJECTED"
    assert len(agg_ooo.out_of_order_events) == 1


def test_v315_r5_01_bounded_diagnostics_and_eviction_accounting(tmp_path):
    """R5-01: Bound out_of_session_rejections (1000) & health.events (2000) with exact totals, eviction, & scrubbing."""
    from zoneinfo import ZoneInfo

    from ml_data.prospective_shadow.aggregator import (
        KNOWN_OUT_OF_SESSION_CLASSIFICATIONS,
        MAX_DIAGNOSTIC_HISTORY_RECORDS,
        MAX_OUT_OF_SESSION_REJECTION_HISTORY,
    )
    from ml_data.prospective_shadow.client import MAX_HEALTH_DIAGNOSTIC_EVENTS

    ny_tz = ZoneInfo("America/New_York")

    def _et(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
        return datetime(y, m, d, hh, mm, tzinfo=ny_tz).astimezone(timezone.utc)

    # 1. Aggregator > 1,000 out-of-session rejections across fixed categories (PRE_MARKET, POST_MARKET, CLOSED, HOLIDAY)
    agg = BarAggregator5m()
    total_events = 1250
    expected_cat_counts = {k: 0 for k in KNOWN_OUT_OF_SESSION_CLASSIFICATIONS}
    for idx in range(total_events):
        mod = idx % 4
        if mod == 0:
            ts = _et(2026, 12, 7, 4, 0) + timedelta(minutes=(idx // 4) % 300)  # PRE_MARKET (04:00..08:59)
            expected_cat_counts["PRE_MARKET"] += 1
        elif mod == 1:
            ts = _et(2026, 12, 7, 16, 0) + timedelta(minutes=(idx // 4) % 230)  # POST_MARKET (16:00..19:49)
            expected_cat_counts["POST_MARKET"] += 1
        elif mod == 2:
            ts = _et(2026, 12, 7, 21, 0) + timedelta(minutes=(idx // 4) % 175)  # CLOSED (Nasdaq 23/5 21:00..23:54)
            expected_cat_counts["CLOSED"] += 1
        else:
            ts = _et(2026, 12, 25, 10, 0) + timedelta(minutes=(idx // 4) % 200)  # HOLIDAY
            expected_cat_counts["HOLIDAY"] += 1

        ev = IncomingBarEvent.from_alpaca_ws_dict(
            {"T": "b", "S": "AAPL", "t": ts.isoformat().replace("+00:00", "Z"), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},
            feed_identity=FEED_IEX,
            received_timestamp_utc=ts + timedelta(seconds=1),
            sequence_id=f"seq-{idx:04d}",
        )
        res = agg.ingest_event(ev)
        assert res["status"] == "OUT_OF_REGULAR_SESSION"

    assert len(agg.out_of_session_rejections) == MAX_OUT_OF_SESSION_REJECTION_HISTORY == 1000
    assert agg.out_of_session_rejections_total == total_events
    assert agg.non_regular_events_ignored == total_events
    assert agg.out_of_session_rejections_evicted == 250
    # Deterministic oldest-first eviction: retained span is seq-0250 .. seq-1249
    assert agg.out_of_session_rejections[0].source_sequence_id == "seq-0250"
    assert agg.out_of_session_rejections[-1].source_sequence_id == f"seq-{total_events - 1:04d}"
    # Fixed category dictionary reconciles strictly; no synthetic missing bars created
    assert tuple(agg.out_of_session_counts_by_category.keys()) == KNOWN_OUT_OF_SESSION_CLASSIFICATIONS
    assert agg.out_of_session_counts_by_category == expected_cat_counts
    assert sum(agg.out_of_session_counts_by_category.values()) == agg.out_of_session_rejections_total
    assert agg.missing_bars_total == 0 and len(agg.missing_bars) == 0

    diag = agg.diagnostic_summary()
    assert diag["out_of_session_retained"] == 1000 and diag["out_of_session_evicted"] == 250

    # Verify secondary diagnostic lists obey MAX_DIAGNOSTIC_HISTORY_RECORDS
    agg_sec = BarAggregator5m()
    for m_idx in range(MAX_DIAGNOSTIC_HISTORY_RECORDS + 50):
        agg_sec.record_missing_bucket(symbol="AAPL", feed_identity=FEED_IEX, bucket_start_utc=_et(2026, 12, 7, 9, 30))
    assert len(agg_sec.missing_bars) == MAX_DIAGNOSTIC_HISTORY_RECORDS == 1000
    assert agg_sec.missing_bars_total == 1050 and agg_sec.missing_bars_evicted == 50

    # 2. Runner & Health > 2,000 events + payload/credential scrubbing + unchanged RTH aggregation/storage
    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    runner = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
    initial_events = runner.health_events_total  # 1 (RTH_POLICY_CONFIGURED)
    assert initial_events == 1

    extra_events = 2300
    for idx in range(extra_events):
        runner.health.record_event(
            "OUT_OF_REGULAR_SESSION",
            "INFO",
            f"diag-{idx:04d}",
            details={
                "seq": idx,
                "raw_payload": '[{"secret":"WS_RAW"}]',
                "secret_key": "SUPER_SECRET_SHOULD_NOT_LEAK",
                "key_id": "PK_RAW",
            },
        )

    assert len(runner.health.events) == MAX_HEALTH_DIAGNOSTIC_EVENTS == 2000
    expected_total = initial_events + extra_events
    assert runner.health_events_total == expected_total
    assert runner.health_events_evicted == expected_total - MAX_HEALTH_DIAGNOSTIC_EVENTS
    # Oldest retained event after evicting 1 initial + 300 loop events is diag-0300; newest is diag-2299
    assert runner.health.events[0].message == "diag-0300"
    assert runner.health.events[-1].message == "diag-2299"
    # Verify NO raw payload or unredacted credentials exist anywhere in retained events
    for ev in runner.health.events:
        assert "raw_payload" not in ev.details
        assert ev.details.get("secret_key") == "[REDACTED]"
        assert ev.details.get("key_id") == "[REDACTED]"
        assert "SUPER_SECRET" not in ev.message

    # Confirm valid RTH bars still aggregate cleanly & flush to tmp_path after eviction
    for i in range(5):
        rth_ts = _et(2026, 12, 7, 9, 30 + i)
        res = runner.handle_json_payload(
            json.dumps([{"T": "b", "S": "FAKEPACA", "t": rth_ts.isoformat().replace("+00:00", "Z"), "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "10"}]),
            receive_ts_utc=rth_ts + timedelta(seconds=1),
        )
        assert res["bars_accepted"] == 1
    ready_rth = runner.aggregator.close_ready_buckets(_et(2026, 12, 7, 9, 35, ) + timedelta(seconds=10))
    assert len(ready_rth) == 1
    root = tmp_path / "r5_01_rth_ok"
    reset_process_storage_accounting_for_root(root)
    w = ShadowStorageWriter(root, circuit_breaker=StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB))
    assert runner._flush_ready_bars_to_storage(storage_writer=w, bars=ready_rth) == 1
    assert runner.bars_persisted == 1


def test_v315_r5_02_partial_multimonth_flush_and_retry_accounting(tmp_path):
    """R5-02: Per-month immediate bars_persisted commit credit, explicit partial status, retry dedup, & conflict safety."""
    from zoneinfo import ZoneInfo

    from ml_data.prospective_shadow.client import MAX_COMMITTED_BAR_LEDGER_ENTRIES

    ny_tz = ZoneInfo("America/New_York")

    def _et(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
        return datetime(y, m, d, hh, mm, tzinfo=ny_tz).astimezone(timezone.utc)

    def _mk_rth_5m(sym: str, y: int, m: int, d: int, hh: int, mm: int):
        a = BarAggregator5m(regular_session_only=True)
        t0 = _et(y, m, d, hh, mm)
        for i in range(5):
            a.ingest_event(_bar_1m(sym, t0 + timedelta(minutes=i), "190", "191", "189", "190.5"))
        return a.flush_all_remaining()[0]

    # Two-month deterministic RTH batch: Month A (2026-11: 3 bars), Month B (2026-12: 2 bars)
    month_a = [_mk_rth_5m("AAPL", 2026, 11, 25, 9, 30 + (5 * k)) for k in range(3)]
    month_b = [_mk_rth_5m("AAPL", 2026, 12, 7, 9, 30 + (5 * k)) for k in range(2)]
    two_month_batch = month_a + month_b

    class _ControllableWriter:
        def __init__(self, fail_months: set[str] | None = None) -> None:
            self.fail_months = set(fail_months or set())
            self.written_months: list[str] = []

        def write_monthly_bars_parquet(self, *, year_month: str, feed_subdir: str, bars, **kwargs):
            if year_month in self.fail_months:
                raise StorageReserveBreachError(f"controlled failure on {year_month}")
            self.written_months.append(year_month)
            return {"year_month": year_month, "row_count": len(bars)}

    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))

    # Scenario 1: Attempt 1 fails on Month B -> Month A (+3) immediately credited; Attempt 2 retry -> Month A NOT double-credited, Month B (+2) -> total 5!
    runner1 = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
    w1 = _ControllableWriter(fail_months={"2026-12"})
    with pytest.raises(StorageReserveBreachError, match="2026-12"):
        runner1._flush_ready_bars_to_storage(storage_writer=w1, bars=two_month_batch)
    assert runner1.bars_persisted == 3
    disp1 = runner1.last_flush_disposition
    assert disp1["status"] == "PARTIAL_COMMIT_FAILED"
    assert disp1["committed_months"] == ["2026-11"]
    assert disp1["uncommitted_months"] == ["2026-12"]
    assert disp1["failed_months"] == ["2026-12"]
    assert disp1["committed_bars_count"] == 3 and disp1["uncommitted_bars_count"] == 2
    assert disp1["bars_persisted"] == 3

    # Clear Month B failure and retry entire 5-bar batch -> Month A adds 0, Month B adds 2 -> exact total 5!
    w1.fail_months.clear()
    assert runner1._flush_ready_bars_to_storage(storage_writer=w1, bars=two_month_batch) == 2
    assert runner1.bars_persisted == 5
    disp_retry = runner1.last_flush_disposition
    assert disp_retry["status"] == "ACCEPTED"
    assert disp_retry["committed_months"] == ["2026-11", "2026-12"]
    assert disp_retry["uncommitted_months"] == []
    assert disp_retry["newly_credited_bars_count"] == 2

    # Scenario 2: Repeated successful flush MUST NOT double-count
    assert runner1._flush_ready_bars_to_storage(storage_writer=w1, bars=two_month_batch) == 2
    assert runner1.bars_persisted == 5
    assert runner1.last_flush_disposition["newly_credited_bars_count"] == 0
    assert len(runner1._committed_bar_ledger) <= MAX_COMMITTED_BAR_LEDGER_ENTRIES

    # Scenario 3: First month fails -> persisted increment == 0
    runner_first_fail = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
    w_first_fail = _ControllableWriter(fail_months={"2026-11"})
    with pytest.raises(StorageReserveBreachError, match="2026-11"):
        runner_first_fail._flush_ready_bars_to_storage(storage_writer=w_first_fail, bars=two_month_batch)
    assert runner_first_fail.bars_persisted == 0
    assert runner_first_fail.last_flush_disposition["status"] == "FAILED"
    assert runner_first_fail.last_flush_disposition["committed_months"] == []
    assert runner_first_fail.last_flush_disposition["uncommitted_months"] == ["2026-11", "2026-12"]

    # Scenario 4: Both succeed upfront -> persisted increment == 5
    runner_both = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
    assert runner_both._flush_ready_bars_to_storage(storage_writer=_ControllableWriter(), bars=two_month_batch) == 2
    assert runner_both.bars_persisted == 5

    # Scenario 5: Real ShadowStorageWriter preserves Month A atomic Parquet & detects conflict even after retry
    real_root = tmp_path / "r5_02_real_pq"
    reset_process_storage_accounting_for_root(real_root)
    real_writer = ShadowStorageWriter(real_root, circuit_breaker=StorageCircuitBreaker(real_root, free_bytes_fn=lambda _: 45 * GIB))

    class _FailDecRealWriter:
        def __init__(self, inner: ShadowStorageWriter) -> None:
            self._inner = inner
            self.resolved_root = inner.resolved_root
            self.fail_dec = True

        def write_monthly_bars_parquet(self, *, year_month: str, feed_subdir: str, bars, **kwargs):
            if year_month == "2026-12" and self.fail_dec:
                raise StorageReserveBreachError("simulated reserve breach on 2026-12")
            return self._inner.write_monthly_bars_parquet(year_month=year_month, feed_subdir=feed_subdir, bars=bars, **kwargs)

    proxy_w = _FailDecRealWriter(real_writer)
    runner_real = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
    with pytest.raises(StorageReserveBreachError):
        runner_real._flush_ready_bars_to_storage(storage_writer=proxy_w, bars=two_month_batch)  # type: ignore[arg-type]
    assert runner_real.bars_persisted == 3
    pq_nov = real_root / "bars_test_5m" / "2026-11" / "bars_5m_2026-11.parquet"
    assert pq.read_table(pq_nov).num_rows == 3

    proxy_w.fail_dec = False
    assert runner_real._flush_ready_bars_to_storage(storage_writer=proxy_w, bars=two_month_batch) == 2  # type: ignore[arg-type]
    assert runner_real.bars_persisted == 5
    assert pq.read_table(real_root / "bars_test_5m" / "2026-12" / "bars_5m_2026-12.parquet").num_rows == 2

    # Conflicting observation in Month A still fails closed (StorageConflictError)
    from dataclasses import replace

    conflict_bar = replace(month_a[0], close=Decimal("999.99"))
    with pytest.raises(StorageConflictError):
        runner_real._flush_ready_bars_to_storage(storage_writer=proxy_w, bars=[conflict_bar])  # type: ignore[arg-type]
    assert runner_real.bars_persisted == 5

    # Scenario 6: Cancellation during continuous session does NOT falsely increment bars_persisted
    async def _run_cancel_no_persist():
        ev_wait = asyncio.Event()

        async def _stall():
            await ev_wait.wait()

        ws_c = _MockWS(
            [
                _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
                _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
                _MockMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["FAKEPACA"]}]'),
                _MockMsg(
                    aiohttp.WSMsgType.TEXT,
                    json.dumps([{"T": "b", "S": "FAKEPACA", "t": _et(2026, 12, 7, 9, 30).isoformat().replace("+00:00", "Z"), "o": "100", "h": "101", "l": "99", "c": "100.5", "v": "10"}]),
                ),
                _stall,
            ]
        )
        r_cancel = AlpacaStreamRunner(runtime_config=cfg, aggregator=BarAggregator5m(regular_session_only=True))
        task = asyncio.create_task(
            r_cancel.run_session_async(
                ws_factory=lambda _: ws_c,
                credential=ShadowDataCredential(key_id="PKSMOKE", secret_key="SECRET", source="test"),
                storage_writer=real_writer,
                clock_fn=lambda: _et(2026, 12, 7, 9, 30) + timedelta(seconds=1),
                flush_incomplete_on_shutdown=True,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert r_cancel.bars_persisted == 0

    asyncio.run(_run_cancel_no_persist())
