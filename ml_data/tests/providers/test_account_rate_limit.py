"""Phase 2.4 Workstream B: account-wide cross-process Alpaca rate gate (offline; injected clocks; temp dirs only)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from email.utils import format_datetime
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ml_data.providers._filelock import FileLock
from ml_data.providers.account_rate_limit import (
    ACCOUNT_HARD_MAX_PER_MINUTE,
    AccountLimitConfig,
    AccountRateLimitClockError,
    AccountRateLimitConfigError,
    AccountRateLimitStateError,
    AccountRateLimitTripped,
    AccountRateLimitWaitExceeded,
    AlpacaAccountRateGate,
)

REPO = Path(__file__).resolve().parents[3]


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t
        self.sleeps = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def gate(tmp_path, clock=None, **kw):
    c = clock or Clock()
    return AlpacaAccountRateGate(AccountLimitConfig(**kw), tmp_path, wall_clock=c, sleeper=c.sleep), c


def test_config_fails_closed_on_unknown_or_excessive_limits():
    for bad in (dict(owner_ceiling=0), dict(plan_limit=0), dict(owner_ceiling=ACCOUNT_HARD_MAX_PER_MINUTE + 1),
                dict(owner_ceiling=True), dict(scope="fake:x"), dict(window_s=30.0), dict(max_wait_s=0),
                dict(remaining_reserve=-1), dict(owner_ref=" ")):
        with pytest.raises(AccountRateLimitConfigError):
            AccountLimitConfig(**bad)


def test_ceiling_is_min_of_owner_plan_and_server_and_server_never_raises_it(tmp_path):
    g, c = gate(tmp_path, owner_ceiling=100, plan_limit=200)
    st = {"server_limit": None}
    assert g.effective_ceiling(st) == 100
    assert g.effective_ceiling({"server_limit": 50}) == 50
    assert g.effective_ceiling({"server_limit": 10_000}) == 100
    g2, _ = gate(tmp_path / "b", owner_ceiling=100, plan_limit=60)
    assert g2.effective_ceiling(st) == 60


def test_sliding_window_waits_for_the_oldest_grant(tmp_path):
    g, c = gate(tmp_path, owner_ceiling=5, max_wait_s=120)
    for _ in range(5):
        assert g.acquire() == 0.0
    w = g.acquire()
    assert w == pytest.approx(60.0) and c.sleeps == [pytest.approx(60.0)]
    assert g.snapshot()["total_granted"] == 6


def test_two_gate_objects_on_one_directory_share_the_account(tmp_path):
    c = Clock()
    a = AlpacaAccountRateGate(AccountLimitConfig(owner_ceiling=4, max_wait_s=1), tmp_path, wall_clock=c, sleeper=c.sleep)
    b = AlpacaAccountRateGate(AccountLimitConfig(owner_ceiling=4, max_wait_s=1), tmp_path, wall_clock=c, sleeper=c.sleep)
    a.acquire(); b.acquire(); a.acquire(); b.acquire()
    with pytest.raises(AccountRateLimitWaitExceeded):
        a.acquire()
    with pytest.raises(AccountRateLimitWaitExceeded):
        b.acquire()


def test_server_limit_header_lowers_the_ceiling_for_every_process(tmp_path):
    g, c = gate(tmp_path, owner_ceiling=100, max_wait_s=1)
    g.observe_response(200, {"X-RateLimit-Limit": "3", "X-RateLimit-Remaining": "50"})
    other = AlpacaAccountRateGate(AccountLimitConfig(owner_ceiling=100, max_wait_s=1), tmp_path, wall_clock=c,
                                  sleeper=c.sleep)
    for _ in range(3):
        other.acquire()
    with pytest.raises(AccountRateLimitWaitExceeded):
        other.acquire()


def test_remaining_zero_blocks_until_reset_and_long_resets_fail_closed(tmp_path):
    g, c = gate(tmp_path, max_wait_s=30)
    g.observe_response(200, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(c.t + 20))})
    assert g.acquire() == pytest.approx(20.0)
    g.observe_response(200, {"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": str(int(c.t + 500))})
    with pytest.raises(AccountRateLimitWaitExceeded):
        g.acquire()


def test_remaining_at_reserve_without_reset_blocks_one_window(tmp_path):
    g, c = gate(tmp_path, max_wait_s=120)
    g.observe_response(200, {"X-RateLimit-Remaining": "2"})
    assert g.acquire() == pytest.approx(60.0)


def test_retry_after_seconds_and_http_date(tmp_path):
    g, c = gate(tmp_path, max_wait_s=120)
    g.observe_response(429, {"Retry-After": "7"})
    assert g.acquire() == pytest.approx(7.0)
    when = datetime.fromtimestamp(c.t + 11, tz=timezone.utc)
    g.observe_response(429, {"Retry-After": format_datetime(when, usegmt=True)})
    assert g.acquire() == pytest.approx(11.0, abs=1.0)


def test_429_backoff_then_breaker_trips_persistently_and_needs_an_operator_ref(tmp_path):
    g, c = gate(tmp_path, max_consecutive_429=3, trip_cooldown_s=900, max_wait_s=120)
    g.observe_response(429, {})
    assert g.acquire() == pytest.approx(1.0)
    g.observe_response(429, {})
    assert g.acquire() == pytest.approx(2.0)
    g.observe_response(429, {})
    with pytest.raises(AccountRateLimitTripped):
        g.acquire()
    fresh = AlpacaAccountRateGate(AccountLimitConfig(), tmp_path, wall_clock=c, sleeper=c.sleep)   # "restart"
    with pytest.raises(AccountRateLimitTripped):
        fresh.acquire()
    with pytest.raises(AccountRateLimitConfigError):
        fresh.reset_breaker(" ")
    fresh.reset_breaker("OPERATOR-TEST-REF")
    c.t += 61
    assert fresh.acquire() >= 0.0


def test_2xx_resets_the_consecutive_429_count(tmp_path):
    g, c = gate(tmp_path, max_consecutive_429=2, max_wait_s=120)
    g.observe_response(429, {})
    g.observe_response(200, {})
    g.observe_response(429, {})
    c.t += 120
    g.acquire()
    assert g.snapshot()["consecutive_429"] == 1


def test_malformed_headers_are_counted_and_never_raise_the_ceiling(tmp_path):
    g, c = gate(tmp_path, owner_ceiling=2, max_wait_s=1)
    g.observe_response(200, {"X-RateLimit-Limit": "abc", "X-RateLimit-Remaining": "x", "Retry-After": "soon"})
    g.observe_response(200, {"X-RateLimit-Limit": "0"})
    assert g.snapshot()["malformed_headers"] == 4
    g.acquire(); g.acquire()
    with pytest.raises(AccountRateLimitWaitExceeded):
        g.acquire()


def test_corrupt_or_foreign_state_fails_closed(tmp_path):
    g, c = gate(tmp_path)
    g.acquire()
    g.state_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(AccountRateLimitStateError):
        g.acquire()
    g.state_path.write_text(json.dumps({"version": "other", "scope": "alpaca:default"}), encoding="utf-8")
    with pytest.raises(AccountRateLimitStateError):
        g.acquire()
    good = g._fresh()
    good["grants"] = ["x"]
    g.state_path.write_text(json.dumps(good), encoding="utf-8")
    with pytest.raises(AccountRateLimitStateError):
        g.acquire()


def test_clock_moving_backwards_fails_closed(tmp_path):
    g, c = gate(tmp_path, clock_tolerance_s=5)
    g.acquire()
    c.t -= 30
    with pytest.raises(AccountRateLimitClockError):
        g.acquire()


def test_lock_held_elsewhere_times_out_and_fails_closed(tmp_path):
    c = Clock()
    t = {"m": 0.0}

    def lock_clock():
        t["m"] += 0.5
        return t["m"]
    g = AlpacaAccountRateGate(AccountLimitConfig(lock_timeout_s=1.0), tmp_path, wall_clock=c, sleeper=lambda s: None,
                              lock_clock=lock_clock)
    with FileLock(g.lock_path):
        with pytest.raises(AccountRateLimitStateError):
            g.acquire()
    assert g.acquire() == 0.0


_CHILD = r"""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ml_data.providers.account_rate_limit import AccountLimitConfig, AlpacaAccountRateGate, AccountRateLimitWaitExceeded
g = AlpacaAccountRateGate(AccountLimitConfig(owner_ceiling=int(sys.argv[3]), max_wait_s=0.05), Path(sys.argv[2]))
ok = refused = 0
for _ in range(int(sys.argv[4])):
    try:
        g.acquire(); ok += 1
    except AccountRateLimitWaitExceeded:
        refused += 1
print(ok, refused)
"""


def test_real_separate_processes_never_exceed_the_account_ceiling(tmp_path):
    """Three OS processes, 40 attempts each, ceiling 50/min on a shared directory: exactly 50 grants in total."""
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    state = tmp_path / "state"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ALPACA_", "APCA_"))}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    procs = [subprocess.Popen([sys.executable, "-B", str(script), str(REPO), str(state), "50", "40"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True) for _ in range(3)]
    oks = refused = 0
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
        a, b = map(int, out.split())
        oks, refused = oks + a, refused + b
    assert oks == 50 and refused == 70
    doc = json.loads((state / "alpaca__default.gate.json").read_text(encoding="utf-8"))
    assert doc["total_granted"] == 50 and len(doc["grants"]) == 50
