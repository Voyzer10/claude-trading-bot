"""Deterministic offline tests for ml_data.pipeline.pilot_o2_cli (no real network, archives, or secrets)."""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.ingestion.quality import expected_grid
from ml_data.pipeline import pilot_o2_cli
from ml_data.providers.contracts import LicenceError, ProviderPolicyError
from ml_data.providers.pilot_roster import ROSTER_ROLES
from ml_data.providers.rate_limit import LimitSource, RateLimitBudget
from ml_data.providers.request_budget import MAX_HTTP_REQUESTS
from ml_data.tests.providers.test_o2_storage_authorization import NOW as O2_NOW, write_o2_bundle
from ml_data.us import AlpacaCredential
from ml_data.us.client import AlpacaHTTPResponse

UTC = timezone.utc
PAPER_TEST_CRED = AlpacaCredential(
    key_id="PKTEST00000000000001",
    secret_key="secret_test_value_never_print",
    source="test_fixture",
    is_paper=True,
)


def _setup_approved_bundle(tmp_path: Path, *, store_dir: Path) -> Path:
    return write_o2_bundle(
        tmp_path / "bundle",
        feeds=["sip"],
        intervals=["5m"],
        adjustments=["raw"],
        date_start="2016-01-01",
        date_end="2019-12-31",
        storage_roots=[str(store_dir)],
    )


def _build_mock_transport(calls: List[Dict[str, Any]], *, retry_429_once: bool = False, fail_aapl_403: bool = False):
    retried = {"done": False}

    def _transport(method: str, url: str, headers: Dict[str, str], params: Dict[str, Any] | None, timeout: float) -> AlpacaHTTPResponse:
        calls.append({"method": method, "url": url, "params": dict(params or {}), "has_key_header": "APCA-API-KEY-ID" in headers})
        u = urllib.parse.urlsplit(url)
        assert u.scheme == "https" and u.netloc == "data.alpaca.markets"
        p = dict(params or {})
        sym = str(p.get("symbols") or "")
        assert p.get("feed") == "sip"
        assert p.get("timeframe") == "5Min"
        assert p.get("adjustment") == "raw"
        assert p.get("asof") is not None

        if fail_aapl_403 and sym == "AAPL":
            return AlpacaHTTPResponse(
                status_code=403,
                body={"message": "subscription does not permit sip test"},
                headers={"X-RateLimit-Remaining": "190"},
            )
        if retry_429_once and not retried["done"]:
            retried["done"] = True
            return AlpacaHTTPResponse(
                status_code=429,
                body={"message": "rate limit hit"},
                headers={"Retry-After": "0", "X-RateLimit-Remaining": "0"},
            )

        start_utc = datetime.fromisoformat(str(p["start"]).replace("Z", "+00:00")).astimezone(UTC)
        end_utc = datetime.fromisoformat(str(p["end"]).replace("Z", "+00:00")).astimezone(UTC)
        slots, _, _ = expected_grid("XNYS", start_utc, end_utc, "5m")
        bars = [
            {
                "t": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "o": 150.0,
                "h": 151.0,
                "l": 149.5,
                "c": 150.5,
                "v": 1200,
                "n": 15,
                "vw": 150.25,
            }
            for slot in slots
        ]
        return AlpacaHTTPResponse(
            status_code=200,
            body={"bars": {sym: bars}, "next_page_token": None},
            headers={"X-RateLimit-Remaining": "199", "X-Request-ID": f"req-{sym}"},
        )

    return _transport


def test_pilot_plan_structure_roster_and_cli_validation(tmp_path: Path) -> None:
    plan = pilot_o2_cli.build_pilot_request_plan()
    assert len(plan.chunks) == 8
    assert sorted({c.symbol for c in plan.chunks}) == sorted(ROSTER_ROLES)
    assert plan.feed == "sip" and plan.timeframe == "5m" and plan.adjustment == "raw"
    assert plan.budget == 150 and plan.worst_case_requests <= 150
    for c in plan.chunks:
        assert c.window.end_utc <= datetime(2026, 1, 1, tzinfo=UTC)
        assert c.window.asof < datetime(2026, 1, 1, tzinfo=UTC).date()
        req = c.bars_request(timeframe=plan.timeframe, feed=plan.feed, adjustment=plan.adjustment)
        assert req.require_asof is True and req.asof == c.window.asof

    for bad_args in (
        ["--feed", "iex", "--dry-run"],
        ["--timeframe", "1Min", "--dry-run"],
        ["--adjustment", "split", "--dry-run"],
        ["--symbols", "AAPL,ABBV,FB,LIN,MSFT", "--dry-run"],
        ["--max-rpm", "101", "--dry-run"],
        ["--budget", "59", "--dry-run"],
        ["--budget", "151", "--dry-run"],
        ["--max-mb", "30", "--dry-run"],
        ["--output-dir", str(Path(__file__).resolve().parents[3]), "--dry-run"],
        ["--output-dir", str(Path(__file__).resolve().parents[3] / "o2-closeout-v1" / "sub"), "--dry-run"],
        ["--output-dir", str(tmp_path / "local_market_data" / "x"), "--dry-run"],
        ["--output-dir", str(tmp_path / "sealed_2026_test"), "--dry-run"],
    ):
        err = io.StringIO()
        code = pilot_o2_cli.run_pilot_o2_cli(bad_args, stdout=io.StringIO(), stderr=err)
        assert code == 1, f"expected refusal for {bad_args}, got {code}"

    # Non-archive directories containing substring 'datasets' remain allowed cleanly
    # (a tmp_path location, so the check is the same on Windows and on the Linux CI runners)
    assert pilot_o2_cli.validate_destination_root(tmp_path / "datasets_store").name == "datasets_store"


def test_preflight_and_dry_run_never_touch_network_or_create_output_dir(tmp_path: Path) -> None:
    out_dir = tmp_path / "pilot_out_never_created"
    calls: List[Dict[str, Any]] = []
    for flag in ("--preflight", "--dry-run"):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        code = pilot_o2_cli.run_pilot_o2_cli(
            [flag, "--output-dir", str(out_dir)],
            stdout=out_buf,
            stderr=err_buf,
            now_fn=lambda: O2_NOW,
            transport_override=_build_mock_transport(calls),
            credential_override=PAPER_TEST_CRED,
        )
        assert code == 0
        txt = out_buf.getvalue()
        assert "TECHNICALLY_VALID (execution_authorized=false)" in txt
        assert "AAPL" in txt and "ABBV" in txt and "FB" in txt and "LIN" in txt
        assert "W1_2016Q1" in txt and "W2_2017NOV" in txt
        assert "hard_budget=150" in txt
        assert "MISSING: O-2_STORAGE_AUTHORIZATION" in txt
        assert "MISSING: G6_ACCOUNT_ENTITLEMENT_A1" in txt
        assert "MISSING: G12_BOUNDED_PILOT_LAUNCH_AUTHORIZATION" in txt
        assert PAPER_TEST_CRED.key_id not in txt and PAPER_TEST_CRED.secret_key not in txt
        assert calls == []
        assert not out_dir.exists()

    # Live AK... key in --preflight is explicitly flagged without printing key values
    live_cred = AlpacaCredential(key_id="AKLIVE00000000000001", secret_key="live_secret", source="test", is_paper=False)
    live_out = io.StringIO()
    c_live = pilot_o2_cli.run_pilot_o2_cli(
        ["--preflight", "--output-dir", str(out_dir)],
        stdout=live_out,
        stderr=io.StringIO(),
        now_fn=lambda: O2_NOW,
        credential_override=live_cred,
    )
    assert c_live == 0 and "PAPER_TRADING_KEY_REQUIRED" in live_out.getvalue()
    assert live_cred.key_id not in live_out.getvalue() and live_cred.secret_key not in live_out.getvalue()


def test_missing_o2_g6_g12_fail_closed_with_zero_dirs_and_zero_network(tmp_path: Path) -> None:
    out_dir = tmp_path / "approved_store"
    calls: List[Dict[str, Any]] = []

    # 1. Missing / PENDING O-2 even with G6 & G12 present
    pending_o2 = write_o2_bundle(
        tmp_path / "pend",
        owner_approval_status="PENDING",
        storage_rights="NOT_CONFIRMED",
        owner_approved_by=None,
        owner_decision_date=None,
        owner_approval_attestation=None,
        storage_roots=[str(out_dir)],
    )
    err1 = io.StringIO()
    c1 = pilot_o2_cli.run_pilot_o2_cli(
        ["--output-dir", str(out_dir), "--o2-auth", str(pending_o2), "--evidence-base-dir", str(tmp_path / "pend"),
         "--g6-ref", "A1-OK", "--g12-ref", "G12-OK"],
        stdout=io.StringIO(), stderr=err1, now_fn=lambda: O2_NOW,
        transport_override=_build_mock_transport(calls), credential_override=PAPER_TEST_CRED,
    )
    assert c1 == 2 and "O-2_STORAGE_AUTHORIZATION" in err1.getvalue()
    assert not out_dir.exists() and calls == []

    # 2. Valid O-2 + G12, missing G6
    ok_o2 = _setup_approved_bundle(tmp_path / "g6", store_dir=out_dir)
    err2 = io.StringIO()
    c2 = pilot_o2_cli.run_pilot_o2_cli(
        ["--output-dir", str(out_dir), "--o2-auth", str(ok_o2), "--evidence-base-dir", str(tmp_path / "g6" / "bundle"),
         "--g12-ref", "G12-OK"],
        stdout=io.StringIO(), stderr=err2, now_fn=lambda: O2_NOW,
        transport_override=_build_mock_transport(calls), credential_override=PAPER_TEST_CRED,
    )
    assert c2 == 2 and "G6_ACCOUNT_ENTITLEMENT_A1" in err2.getvalue()
    assert not out_dir.exists() and calls == []

    # 3. Valid O-2 + G6, missing / placeholder G12
    err3 = io.StringIO()
    c3 = pilot_o2_cli.run_pilot_o2_cli(
        ["--output-dir", str(out_dir), "--o2-auth", str(ok_o2), "--evidence-base-dir", str(tmp_path / "g6" / "bundle"),
         "--g6-ref", "A1-OK", "--g12-ref", "PENDING"],
        stdout=io.StringIO(), stderr=err3, now_fn=lambda: O2_NOW,
        transport_override=_build_mock_transport(calls), credential_override=PAPER_TEST_CRED,
    )
    assert c3 == 2 and "G12_BOUNDED_PILOT_LAUNCH_AUTHORIZATION" in err3.getvalue()
    assert not out_dir.exists() and calls == []

    # 4. Non-paper live brokerage key rejected fail-closed before creating output dir
    live_cred = AlpacaCredential(key_id="AKLIVE00000000000001", secret_key="live_secret", source="test", is_paper=False)
    err4 = io.StringIO()
    c4 = pilot_o2_cli.run_pilot_o2_cli(
        ["--output-dir", str(out_dir), "--o2-auth", str(ok_o2), "--evidence-base-dir", str(tmp_path / "g6" / "bundle"),
         "--g6-ref", "A1-OK", "--g12-ref", "G12-OK"],
        stdout=io.StringIO(), stderr=err4, now_fn=lambda: O2_NOW,
        transport_override=_build_mock_transport(calls), credential_override=live_cred,
    )
    assert c4 == 1 and "Paper-trading-only" in err4.getvalue()
    assert not out_dir.exists() and calls == []

    # 5. Raw '..' path traversal on --o2-auth is preserved and rejected fail-closed
    trav_path = str(ok_o2.parent / ".." / ok_o2.parent.name / ok_o2.name)
    err5 = io.StringIO()
    c5 = pilot_o2_cli.run_pilot_o2_cli(
        ["--output-dir", str(out_dir), "--o2-auth", trav_path, "--evidence-base-dir", str(tmp_path / "g6" / "bundle"),
         "--g6-ref", "A1-OK", "--g12-ref", "G12-OK"],
        stdout=io.StringIO(), stderr=err5, now_fn=lambda: O2_NOW,
        transport_override=_build_mock_transport(calls), credential_override=PAPER_TEST_CRED,
    )
    assert c5 == 2 and "O-2_STORAGE_AUTHORIZATION" in err5.getvalue() and not out_dir.exists() and calls == []


def test_mocked_approved_pilot_runs_resumes_monitors_and_leaks_zero_secrets(tmp_path: Path, monkeypatch) -> None:
    out_dir = tmp_path / "approved_store"
    o2_path = _setup_approved_bundle(tmp_path, store_dir=out_dir)

    # Patch alpaca_basic_budget jitter to 0.0 for deterministic zero-sleep offline run
    monkeypatch.setattr(
        pilot_o2_cli,
        "alpaca_basic_budget",
        lambda *, account_scope="default": RateLimitBudget(
            scope=f"alpaca:{account_scope}", requests_per_window=200, window_s=60.0,
            limit_source=LimitSource.PUBLIC_DOCS, source_ref="test_docs", jitter_max_s=0.0,
        ),
    )

    t_state = {"now": 1.0}

    def _clock() -> float:
        t_state["now"] += 0.05
        return t_state["now"]

    def _sleeper(dt: float) -> None:
        t_state["now"] += max(0.0, float(dt))

    calls: List[Dict[str, Any]] = []
    out1 = io.StringIO()
    err1 = io.StringIO()
    code1 = pilot_o2_cli.run_pilot_o2_cli(
        [
            "--output-dir", str(out_dir),
            "--o2-auth", str(o2_path),
            "--evidence-base-dir", str(tmp_path / "bundle"),
            "--g6-ref", "A1-SIP-VERIFIED-2026-12-12",
            "--g12-ref", "G12-PILOT-APPROVED-2026-12-12",
        ],
        stdout=out1,
        stderr=err1,
        now_fn=lambda: O2_NOW,
        clock=_clock,
        wall_clock=lambda: 1.8e9 + t_state["now"],
        sleeper=_sleeper,
        transport_override=_build_mock_transport(calls, retry_429_once=True),
        credential_override=PAPER_TEST_CRED,
        env_limiter_dir_override=tmp_path / "gate_dir",
    )
    assert code1 == 0, f"stderr={err1.getvalue()} stdout={out1.getvalue()}"
    log1 = out1.getvalue()
    assert err1.getvalue() == ""

    # Verify all 13 live telemetry elements appear & 0 credentials / secrets leaked
    for required_tok in (
        "[pilot][INIT]", "[pilot][CHUNK_START]", "[pilot][CHUNK_DONE]", "[pilot][SUMMARY]",
        "symbols=", "sym=AAPL", "sym=ABBV", "sym=FB", "sym=LIN",
        "window=W1_2016Q1", "window=W2_2017NOV", "chunk=8/8",
        "pages=", "bars=", "req=", "rate=", "retries=1", "failed=0",
        "elapsed=", "throughput=", "ckpt=", "resume=FRESH_START",
        "role=NEGATIVE_CONTROL_UNCOMMITTED",
    ):
        assert required_tok in log1, f"missing {required_tok!r} in output"
    assert PAPER_TEST_CRED.key_id not in log1 and PAPER_TEST_CRED.secret_key not in log1
    assert "APCA-API-KEY" not in log1
    # 8 chunks + 1 retried 429 = 9 transport calls
    assert len(calls) == 9
    assert all(c["params"]["feed"] == "sip" and c["params"]["timeframe"] == "5Min" and c["params"]["adjustment"] == "raw" for c in calls)

    summary1 = json.loads(log1.splitlines()[-1].replace("[pilot][SUMMARY] ", ""))
    assert summary1["execution_status"] == "COMPLETE"
    assert summary1["requests_consumed"] == 9 and summary1["retries_total"] == 1
    assert summary1["symbols_completed"] == "4/4"

    # Run 2 (Resume): positive AAPL/ABBV/FB chunks MUST skip from checkpoint without new HTTP calls!
    calls2: List[Dict[str, Any]] = []
    out2 = io.StringIO()
    err2 = io.StringIO()
    code2 = pilot_o2_cli.run_pilot_o2_cli(
        [
            "--output-dir", str(out_dir),
            "--o2-auth", str(o2_path),
            "--evidence-base-dir", str(tmp_path / "bundle"),
            "--g6-ref", "A1-SIP-VERIFIED-2026-12-12",
            "--g12-ref", "G12-PILOT-APPROVED-2026-12-12",
        ],
        stdout=out2,
        stderr=err2,
        now_fn=lambda: O2_NOW,
        clock=_clock,
        wall_clock=lambda: 1.8e9 + t_state["now"] + 100.0,
        sleeper=lambda _: None,
        transport_override=_build_mock_transport(calls2),
        credential_override=PAPER_TEST_CRED,
        env_limiter_dir_override=tmp_path / "gate_dir",
    )
    assert code2 == 0, err2.getvalue()
    log2 = out2.getvalue()
    assert "SKIPPED_ALREADY_COMPLETE" in log2 and "SKIPPED_FROM_CKPT" in log2
    # Only the 2 LIN negative-control chunks (which never commit/checkpoint COMPLETE) issue requests on resume!
    assert len(calls2) == 2
    assert all(c["params"]["symbols"] == "LIN" for c in calls2)


def test_failure_exit_codes_and_size_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_o2_cli,
        "alpaca_basic_budget",
        lambda *, account_scope="default": RateLimitBudget(
            scope=f"alpaca:{account_scope}", requests_per_window=200, window_s=60.0,
            limit_source=LimitSource.PUBLIC_DOCS, source_ref="test_docs", jitter_max_s=0.0,
        ),
    )

    # 1. HTTP 403 on AAPL -> exit code 1, failed=2 (both AAPL chunks fail), non-zero status
    out_dir = tmp_path / "approved_store"
    o2_path = _setup_approved_bundle(tmp_path, store_dir=out_dir)
    calls: List[Dict[str, Any]] = []
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = pilot_o2_cli.run_pilot_o2_cli(
        [
            "--output-dir", str(out_dir), "--o2-auth", str(o2_path),
            "--evidence-base-dir", str(tmp_path / "bundle"),
            "--g6-ref", "A1-OK", "--g12-ref", "G12-OK",
        ],
        stdout=out_buf, stderr=err_buf, now_fn=lambda: O2_NOW,
        wall_clock=lambda: 1.8e9, sleeper=lambda _: None,
        transport_override=_build_mock_transport(calls, fail_aapl_403=True),
        credential_override=PAPER_TEST_CRED,
        env_limiter_dir_override=tmp_path / "gate_err",
    )
    assert code == 1
    summary = json.loads(out_buf.getvalue().splitlines()[-1].replace("[pilot][SUMMARY] ", ""))
    assert summary["execution_status"] == "FAILED" and summary["failed_requests"] >= 2

    # 2. Pre-chunk download size cap (max-mb=0.001) triggers DownloadSizeLimitError cleanly -> exit code 1
    out_dir2 = tmp_path / "approved_store_2"
    o2_path2 = _setup_approved_bundle(tmp_path / "s2", store_dir=out_dir2)
    out_dir2.mkdir(parents=True, exist_ok=True)
    (out_dir2 / "preexisting_2kb.bin").write_bytes(b"x" * 2048)
    err_sz = io.StringIO()
    c_sz = pilot_o2_cli.run_pilot_o2_cli(
        [
            "--output-dir", str(out_dir2), "--o2-auth", str(o2_path2),
            "--evidence-base-dir", str(tmp_path / "s2" / "bundle"),
            "--g6-ref", "A1-OK", "--g12-ref", "G12-OK", "--max-mb", "0.001",
        ],
        stdout=io.StringIO(), stderr=err_sz, now_fn=lambda: O2_NOW,
        wall_clock=lambda: 1.8e9, sleeper=lambda _: None,
        transport_override=_build_mock_transport([]), credential_override=PAPER_TEST_CRED,
        env_limiter_dir_override=tmp_path / "gate_sz",
    )
    assert c_sz == 1 and "DownloadSizeLimitError" in err_sz.getvalue()

    # 3. Post-chunk download size cap (--max-mb 1.0 -> chunk 1 produces > 1 MiB) triggers DownloadSizeLimitError
    out_dir3 = tmp_path / "approved_store_3"
    o2_path3 = _setup_approved_bundle(tmp_path / "s3", store_dir=out_dir3)
    calls3: List[Dict[str, Any]] = []
    err_post = io.StringIO()
    c_post = pilot_o2_cli.run_pilot_o2_cli(
        [
            "--output-dir", str(out_dir3), "--o2-auth", str(o2_path3),
            "--evidence-base-dir", str(tmp_path / "s3" / "bundle"),
            "--g6-ref", "A1-OK", "--g12-ref", "G12-OK", "--max-mb", "1.0",
        ],
        stdout=io.StringIO(), stderr=err_post, now_fn=lambda: O2_NOW,
        wall_clock=lambda: 1.8e9, sleeper=lambda _: None,
        transport_override=_build_mock_transport(calls3), credential_override=PAPER_TEST_CRED,
        env_limiter_dir_override=tmp_path / "gate_post",
    )
    assert c_post == 1 and "DownloadSizeLimitError" in err_post.getvalue() and len(calls3) == 1


def test_non_temp_persistent_root_and_shared_gate_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        pilot_o2_cli,
        "alpaca_basic_budget",
        lambda *, account_scope="default": RateLimitBudget(
            scope=f"alpaca:{account_scope}", requests_per_window=200, window_s=60.0,
            limit_source=LimitSource.PUBLIC_DOCS, source_ref="test_docs", jitter_max_s=0.0,
        ),
    )

    # A root outside the system temp dir. Point tempfile at a private "temp" under tmp_path so a sibling
    # directory is non-temporary on every platform; the parent of the real temp dir (e.g. "/" on Linux CI)
    # is not writable on the runners.
    fake_system_tmp = tmp_path / "system_tmp"
    fake_system_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_system_tmp))
    outside_dir = tmp_path / f"pilot_cli_nontemp_root_{os.getpid()}"
    shared_gate_env_dir = tmp_path / "shared_env_gate"
    if outside_dir.exists():
        shutil.rmtree(outside_dir)
    try:
        o2_outside = _setup_approved_bundle(tmp_path / "out_bundle", store_dir=outside_dir)
        # 1. Non-TEMP root without --owner-storage-ref MUST fail closed BEFORE creating any directory
        err_missing = io.StringIO()
        calls_none: List[Dict[str, Any]] = []
        c_missing = pilot_o2_cli.run_pilot_o2_cli(
            [
                "--output-dir", str(outside_dir), "--o2-auth", str(o2_outside),
                "--evidence-base-dir", str(tmp_path / "out_bundle" / "bundle"),
                "--g6-ref", "A1-OK", "--g12-ref", "G12-OK",
            ],
            stdout=io.StringIO(), stderr=err_missing, now_fn=lambda: O2_NOW,
            transport_override=_build_mock_transport(calls_none), credential_override=PAPER_TEST_CRED,
        )
        assert c_missing == 2 and "OWNER_STORAGE_AUTHORIZATION_REF" in err_missing.getvalue()
        assert not outside_dir.exists() and calls_none == []

        # 2. Non-TEMP root with valid --owner-storage-ref & whitespace-padded ALPACA_ACCOUNT_LIMITER_DIR succeeds
        #    and shares gate state via ALPACA_ACCOUNT_LIMITER_DIR instead of output_dir/_account_gate
        monkeypatch.setenv("ALPACA_ACCOUNT_LIMITER_DIR", f"  {shared_gate_env_dir}  ")
        t_state = {"now": 10.0}

        def _clock() -> float:
            t_state["now"] += 0.05
            return t_state["now"]

        calls_ok: List[Dict[str, Any]] = []
        out_ok = io.StringIO()
        err_ok = io.StringIO()
        c_ok = pilot_o2_cli.run_pilot_o2_cli(
            [
                "--output-dir", str(outside_dir), "--o2-auth", str(o2_outside),
                "--evidence-base-dir", str(tmp_path / "out_bundle" / "bundle"),
                "--owner-storage-ref", "OWNER-AUTH-2026-12-12-PILOT-TEST",
                "--g6-ref", "A1-OK", "--g12-ref", "G12-OK", "--recheck",
            ],
            stdout=out_ok, stderr=err_ok, now_fn=lambda: O2_NOW,
            clock=_clock, wall_clock=lambda: 1.8e9 + t_state["now"], sleeper=lambda _: None,
            transport_override=_build_mock_transport(calls_ok), credential_override=PAPER_TEST_CRED,
        )
        assert c_ok == 0, f"stderr={err_ok.getvalue()}"
        assert not (outside_dir / "_account_gate").exists()
        assert (shared_gate_env_dir / "alpaca__default.gate.json").exists()
        assert len(calls_ok) == 8
    finally:
        if outside_dir.exists():
            shutil.rmtree(outside_dir, ignore_errors=True)
