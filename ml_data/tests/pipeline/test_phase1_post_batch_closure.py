"""Phase 1 post-batch closure: final55 gap evidence, canonical-v2 corporate-action inputs, Cohort 1 D2 correction.

Offline and synthetic only (no network, no real archives)."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from ml_data.pipeline import cohort_corporate_actions as CCA
from ml_data.pipeline import cohort1_reclassify_v2 as C1
from ml_data.pipeline import final55_gaps as FG
from ml_data.pipeline import trade_evidence as TE

WINDOW = {"window_id": "ABC_PRE_LISTING", "symbol": "ABC", "start_utc": "2021-03-23T00:00:00+00:00",
          "end_utc": "2021-04-14T17:25:00+00:00", "expected_regular_bars": []}
HOST = "https://data.alpaca.markets"


def _write_pre_listing(d: Path, trades: list, complete: bool = True) -> None:
    body = {"trades": {"ABC": trades} if trades else {}, "next_page_token": None}
    page = {"page_index": 0, "body": body, "body_sha256": hashlib.sha256(TE._canon(body)).hexdigest(), "request_id": "r1"}
    payload = {"version": FG.VERSION, "window": WINDOW, "pages": [page], "pagination_complete": complete, "error": None}
    raw = TE._canon(payload)
    gz = gzip.compress(raw, mtime=0)
    d.mkdir(parents=True, exist_ok=True)
    (d / "ABC_PRE_LISTING.json.gz").write_bytes(gz)
    (d / "ABC_PRE_LISTING.meta.json").write_text(json.dumps({
        "query_fingerprint": FG.pre_listing_fingerprint(WINDOW, HOST), "provider_host": HOST,
        "raw_gz_sha256": hashlib.sha256(gz).hexdigest(), "raw_payload_sha256": hashlib.sha256(raw).hexdigest()}))


def test_pre_listing_archive_is_verified_and_tampering_rejected(tmp_path: Path) -> None:
    _write_pre_listing(tmp_path, [])
    payload, why = FG.verify_pre_listing_archive(tmp_path, WINDOW, None)          # host taken from the meta
    assert why == "OK" and payload is not None and payload["pagination_complete"]
    other = {**WINDOW, "end_utc": "2021-04-15T00:00:00+00:00"}                     # a different query never reuses it
    assert FG.verify_pre_listing_archive(tmp_path, other, HOST)[1] == "QUERY_FINGERPRINT_MISMATCH"
    gz = tmp_path / "ABC_PRE_LISTING.json.gz"
    data = gz.read_bytes()
    gz.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))
    assert FG.verify_pre_listing_archive(tmp_path, WINDOW, HOST)[1] == "GZ_HASH_MISMATCH"
    assert FG.verify_pre_listing_archive(tmp_path / "none", WINDOW, HOST)[1] == "NO_ARCHIVE"


def test_check_out_refuses_pilot_and_source_dirs(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        FG._check_out(tmp_path / "pilot_sip_desktop_v1" / "x", tmp_path / "root")
    with pytest.raises(ValueError):
        FG._check_out(tmp_path / "root" / "out", tmp_path / "root")
    FG._check_out(tmp_path / "out", tmp_path / "root")


def test_throttle_spaces_requests() -> None:
    import time

    class C:
        data_base_url = HOST

        def request(self, *a: Any, **k: Any) -> str:
            return "ok"

    t = FG._Throttled(C(), rps=20.0)
    t0 = time.monotonic()
    for _ in range(4):
        assert t.request("data", "/x") == "ok"
    assert time.monotonic() - t0 >= 3 * (1 / 20.0) * 0.9 and t.requests == 4


def test_plan_uses_full_session_only_for_long_intervals() -> None:
    class Cal:
        class inner:
            @staticmethod
            def extended_hours_bounds(day: Any, require_verified: bool = True) -> Any:
                from datetime import datetime, timezone
                return (None, datetime(2022, 3, 8, 14, 30, tzinfo=timezone.utc), datetime(2022, 3, 8, 21, 0, tzinfo=timezone.utc))

    short = {"interval_id": "X", "bar_count": 3, "interval_start_ny": "2022-03-08T10:00:00-05:00"}
    assert FG._plan(short, Cal)["session_bounds"] is None
    long_ = {**short, "bar_count": TE.D1_FULL_WINDOW_MAX_BARS + 1}
    assert FG._plan(long_, Cal)["session_bounds"] is not None


def _seg_manifest(root: Path, base: str) -> None:
    d = root / "canonical" / "manifests" / f"{base}_can_5m"
    d.mkdir(parents=True)
    (d / "v2.json").write_text("{}")


def test_v2_manifests_by_symbol_reads_cohort_and_final55_layouts(tmp_path: Path) -> None:
    c = tmp_path / "cohort1_v2"
    (c / "reports").mkdir(parents=True)
    (c / "reports" / "regeneration_summary.json").write_text(json.dumps({"chunk_records": [
        {"symbol": "WMT", "segments": [{"dataset_base": "v2_wmt_2025"}, {"dataset_base": "v2_wmt_2025_s1"}]}]}))
    for b in ("v2_wmt_2025", "v2_wmt_2025_s1"):
        _seg_manifest(c, b)
    f = tmp_path / "final55"
    (f / "reports").mkdir(parents=True)
    (f / "reports" / "download_status.20261202T000000Z.json").write_text(json.dumps({"results": [
        {"symbol": "ABBV", "segment": "v2_abbv_2020", "canonical": True},
        {"symbol": "SPY", "segment": "v2_spy_2020", "canonical": False}]}))
    _seg_manifest(f, "v2_abbv_2020")
    m = CCA.v2_manifests_by_symbol([c, f])
    assert sorted(m) == ["ABBV", "WMT"] and len(m["WMT"]) == 2              # raw-only SPY never enters
    (c / "canonical" / "manifests" / "v2_wmt_2025_s1_can_5m" / "v2.json").unlink()
    with pytest.raises(FileNotFoundError):
        CCA.v2_manifests_by_symbol([c])


def test_cohort1_raw_bundle_hash_is_verified(tmp_path: Path) -> None:
    bundle: Dict[str, Any] = {"corporate_actions": {"cash_dividends": []}, "pagination_complete": True}
    gz = gzip.compress(json.dumps(bundle).encode())
    sha = hashlib.sha256(gz).hexdigest()
    (tmp_path / "corporate_actions_raw_bundle.json.gz").write_bytes(gz)
    (tmp_path / "corporate_actions_raw_meta.json").write_text(json.dumps({"raw_bundle_sha256": sha, "execution_id": "e"}))
    assert CCA.load_any_raw(tmp_path)["payload_sha256"] == sha
    (tmp_path / "corporate_actions_raw_meta.json").write_text(json.dumps({"raw_bundle_sha256": "0" * 64, "execution_id": "e"}))
    with pytest.raises(ValueError):
        CCA.load_any_raw(tmp_path)


def test_cohort1_wmt_correction_cannot_assert_a_halt() -> None:
    c = C1.WMT_CORRECTION
    assert c["new_classification"] == "UNRESOLVED" and c["forbidden_outcome"] == "VERIFIED_SYMBOL_SPECIFIC_HALT"
    assert c["timestamp_start_utc"] == "2023-01-24T14:35:00+00:00" and c["missing_authoritative_evidence"]
