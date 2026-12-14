"""Synthetic fixtures for the Phase 2 execution-simulation tests (no market data, no network)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ml_data.phase2.bars import Bar
from ml_data.phase2.spec import ExecutionSpec, sha256_json

UTC = timezone.utc
D = Decimal
FIVE = timedelta(minutes=5)
DAY = date(2021, 1, 5)                      # winter: 09:30 ET = 14:30Z, 15:55 ET = 20:55Z, close 21:00Z
OPEN = datetime(2021, 1, 5, 14, 30, tzinfo=UTC)
CLOSE = datetime(2021, 1, 5, 21, 0, tzinfo=UTC)


class FakeSessions:
    """Regular session 14:30Z-21:00Z (or an early close) on every day."""

    def __init__(self, close_hhmm: Tuple[int, int] = (21, 0)) -> None:
        self.close_hhmm = close_hhmm

    def bounds(self, exchange: str, day: date) -> Tuple[datetime, datetime]:
        o = datetime(day.year, day.month, day.day, 14, 30, tzinfo=UTC)
        c = datetime(day.year, day.month, day.day, *self.close_hhmm, tzinfo=UTC)
        return o, c

    def expected_starts(self, exchange: str, day: date) -> List[datetime]:
        o, c = self.bounds(exchange, day)
        out, t = [], o
        while t < c:
            out.append(t)
            t += FIVE
        return out


def bar(t: datetime, o: str, h: str, low: str, c: str, day: date = DAY) -> Bar:
    return Bar(t, t + FIVE, D(o), D(h), D(low), D(c), D("1000"), day, "XNAS", "INST_T", f"rec:{t.isoformat()}",
               "cal-test")


def flat_day(price: str = "100.00", day: date = DAY, n: int = 78) -> List[Bar]:
    o = datetime(day.year, day.month, day.day, 14, 30, tzinfo=UTC)
    return [bar(o + i * FIVE, price, price, price, price, day) for i in range(n)]


def put(bars: List[Bar], i: int, o: str, h: str, low: str, c: str) -> None:
    b = bars[i]
    bars[i] = bar(b.start, o, h, low, c, b.trading_date)


def candidate(bars: Sequence[Bar], dec_idx: int, *, side: str = "long", signal: str = "100.00", stop: str = "99.00",
              target: str = "102.00", sweep_low: str = "99.02", sweep_high: str = "100.50",
              pools: Optional[List[Dict[str, Any]]] = None, unsupported: Optional[List[str]] = None,
              cid: str = "c0") -> Dict[str, Any]:
    """A V6-shaped candidate: long target pool BSL 102.01 -> TP 102.00; SL = sweep_low - 2 ticks = 99.00."""
    if pools is None:
        pools = ([{"pool_id": "bsl1", "side": "BSL", "price": "102.01", "formed_index": 3, "status": "ACTIVE"}]
                 if side == "long" else
                 [{"pool_id": "ssl1", "side": "SSL", "price": "97.99", "formed_index": 3, "status": "ACTIVE"}])
    b = bars[dec_idx]
    feat = {"sweep_low": sweep_low, "sweep_high": sweep_high, "pattern_type": "double_bottom", "rr": 2.0}
    return {"candidate_id": cid, "symbol": "TST", "instrument_id": "INST_T", "exchange": "XNAS",
            "direction": "BUY" if side == "long" else "SELL", "side": side, "setup": f"v6_smc_{side}",
            "trading_date": b.trading_date.isoformat(), "decision_ts_utc": b.end.isoformat(),
            "signal_ts_utc": b.end.isoformat(), "proposed_entry": signal, "stop_loss": stop, "take_profit": target,
            "feature_snapshot": feat, "pools_snapshot_active": pools, "unsupported_ca_in_window": unsupported or [],
            "partition": "DEVELOPMENT", "generation_status": "GENERATED", "input_window_missing_bars": {},
            "source_5m": {"window_rows": 60, "split_reset": False}}


# ------------------------------------------------------------------ synthetic checkpoints (aggregation / folds / MLflow)
def synthetic_checkpoints(symbols: Sequence[str] = ("AAA", "BBB"), start: date = date(2020, 1, 6),
                          end: date = date(2026, 2, 27)) -> Dict[str, Dict[str, Any]]:
    """One candidate per symbol per week; a deterministic mix of wins, losses, timeouts, exclusions and holdout."""
    holdout = ExecutionSpec().folds.final_holdout_start_utc
    out: Dict[str, Dict[str, Any]] = {}
    for si, sym in enumerate(symbols):
        cands, outs, cfs = [], [], []
        d = start
        k = 0
        while d <= end:
            dec = datetime(d.year, d.month, d.day, 15 + si, 0, tzinfo=UTC)
            cid = sha256_json({"s": sym, "t": dec.isoformat()})[:32]
            side = "long" if k % 2 == 0 else "short"
            part = "FINAL_HOLDOUT_SEALED" if dec >= holdout else "DEVELOPMENT"
            cands.append({"candidate_id": cid, "symbol": sym, "direction": "BUY" if side == "long" else "SELL",
                          "side": side, "setup": f"v6_smc_{side}", "trading_date": d.isoformat(),
                          "decision_ts_utc": dec.isoformat(), "partition": part, "generation_status": "GENERATED",
                          "feature_snapshot": {"pattern_type": ("double_top", None)[k % 2]},
                          "input_window_missing_bars": {}, "source_5m": {"window_rows": 40 + k % 30, "split_reset": False}})
            base = {"candidate_id": cid, "symbol": sym, "side": side, "setup": f"v6_smc_{side}",
                    "decision_ts_utc": dec.isoformat(), "trading_date": d.isoformat()}
            if part == "FINAL_HOLDOUT_SEALED":
                outs.append({**base, "outcome_state": "SEALED_HOLDOUT", "outcome_reason": "FINAL_HOLDOUT_NOT_SIMULATED"})
            elif k % 7 == 3:
                outs.append({**base, "outcome_state": "EXCLUDED", "outcome_reason": "RR_BELOW_MIN_AT_ENTRY"})
                cfs.append({**base, "outcome_state": "NEGATIVE", "source": "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE",
                            **_trade_fields(dec, D("-1.04"), D("-1"), 3)})
            elif k % 11 == 5:
                outs.append({**base, "outcome_state": "INVALID_DATA", "outcome_reason": "MISSING_BAR_IN_PATH",
                             "detail": {"gap_classes": ["VENDOR_DATA_GAP"]}})
            else:
                gross = (D("2"), D("-1"), D("0.25"))[k % 3]
                net = gross - D("0.04")
                state = ("POSITIVE", "NEGATIVE", "TIMEOUT")[k % 3]
                outs.append({**base, "outcome_state": state, "exit_reason": ("TARGET", "STOP", "TIMEOUT")[k % 3],
                             **_trade_fields(dec, net, gross, 1 + k % 9)})
            k += 1
            d += timedelta(days=7)
        dev_bars = 1000 + si
        out[sym] = {"symbol": sym, "stats": {"confirmed_setups": len(cands) + 1, "scanner_level_rejections": 1,
                                             "decision_bars": 5000, "candidates": len(cands)},
                    "regular_bars": dev_bars, "data_start_utc": "2020-01-02T14:30:00+00:00",
                    "data_end_utc": "2026-02-27T21:00:00+00:00", "candidates": cands, "outcomes": outs,
                    "counterfactuals": cfs}
    return out


def _trade_fields(dec: datetime, net: Decimal, gross: Decimal, bars_held: int) -> Dict[str, Any]:
    x = dec + bars_held * FIVE
    cost = gross - net
    return {"entry_ts_utc": dec.isoformat(), "exit_ts_utc": x.isoformat(), "label_available_ts_utc": x.isoformat(),
            "gross_r": str(gross), "net_r": str(net), "cost_r": str(cost), "spread_cost_r": str(cost / 2),
            "slippage_cost_r": str(cost / 2), "commission_r": "0", "other_fees_r": "0", "bars_held": bars_held,
            "holding_minutes": bars_held * 5, "mfe_r": "1", "mae_r": "-0.5"}


def fake_doc() -> Dict[str, Any]:
    spec = ExecutionSpec()
    content = {
        "dataset": {"dataset_version": "cohort-canonical-v2", "cohort_root": "synthetic", "phase1_release": "NONE (test)"},
        "symbols": {"AAA": {"coverage": {"start_utc": "2020-01-02T14:30:00+00:00", "end_utc": "2026-02-27T21:00:00+00:00"}},
                    "BBB": {"coverage": {"start_utc": "2020-01-02T14:30:00+00:00", "end_utc": "2026-02-27T21:00:00+00:00"}}},
        "totals": {"symbols": 2, "segments": 2, "parquet_files": 2, "manifest_rows_all_sessions": 2001},
        "calendar": {"source": "test", "sha256": "c" * 64, "versions": ["v-test"]},
        "corporate_actions": {"version": "test", "independent_audit": {"cohort1_verdict": "PASS"},
                              "normalized_sha256": "d" * 64},
        "gap_classification": {"version": "test", "sha256": "e" * 64, "counts": {}},
        "identity": {"eligibility_version": "test"},
        "scanner": {"code_fingerprint": "f" * 64},
        "execution": spec.to_dict(), "execution_spec_sha256": spec.sha256(), "cost_profile_sha256": spec.cost_profile_sha256,
        "owner_decisions": {"path": "test", "sha256": "0" * 64},
    }
    return {"content": content, "content_sha256": sha256_json(content)}
