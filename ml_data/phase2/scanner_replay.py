"""Historical V6 scanner replay for one symbol: deterministic candidate inventory (no execution here).

Replay protocol (spec ``scanner_window``): for every trading day D a fresh ``scanner_v6_bridge.V6SymbolState`` is fed
the REGULAR bars of the previous ``history_sessions`` sessions (warm-up, outputs discarded) and then D's bars one at a
time; a candidate is a setup the bridge reports as confirmed on that bar (``_build_setup_record``: structural SL, pool
TP, entry = the bar's close). This is exactly the live US input (``auto_us.scan_setups``: Yahoo 5d range, regular
hours) evaluated with the bridge's stateless ``setups(rows, i)`` semantics. A window never crosses a split ex-date: it
starts at the ex-date instead (owner decision D4). Bars of D are scanned only from a prefix of ``min_rows_for_scan``
rows on (live ``smc_playbook.owner_setups`` returns nothing below 35 rows). Every bar is a decision bar of exactly one
day's pass, so a replay boundary cannot duplicate a signal.

Only information available at the decision bar's close is used: the scanner state is built from bars that ended at or
before it, and the stored pools snapshot is the decision-time liquidity state.
"""
from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .bars import Bar, GapIndex, SessionBook, date_index
from .spec import CANDIDATE_GENERATION_VERSION, ExecutionSpec, sha256_json

UTC = timezone.utc
FIVE_MIN = timedelta(minutes=5)


def scanner_code_fingerprint(repo_root) -> str:
    """SHA-256 over the scanner_v6 package and the bridge (path + bytes, sorted): the scanner version actually run."""
    from pathlib import Path

    root = Path(repo_root)
    files = sorted(p for p in (root / "scanner_v6").rglob("*.py")) + [root / "scanner_v6_bridge.py"]
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode() + b"\0")
        h.update(p.read_bytes())
    return h.hexdigest()


def rows_sha256(rows: Sequence[tuple]) -> str:
    h = hashlib.sha256()
    for r in rows:
        h.update(("%s|%r|%r|%r|%r|%r\n" % (r[0].isoformat(), r[1], r[2], r[3], r[4], r[5])).encode())
    return h.hexdigest()


def _dec(x: Any) -> str:
    return str(Decimal(repr(float(x))))


def window_start_index(dates: Sequence[date], di: int, history_sessions: int, split_dates: Sequence[date]) -> Tuple[int, bool]:
    """Index of the first trading date of day ``dates[di]``'s scanner window, and whether a split cut it short."""
    ws = max(0, di - history_sessions)
    reset = False
    lo_date, d = dates[ws], dates[di]
    cut = [s for s in split_dates if lo_date < s <= d]
    if cut:
        ws = bisect_right(dates, cut[-1] - timedelta(days=1))   # first trading date >= last split ex-date
        reset = True
    return ws, reset


def missing_starts_by_date(bars: Sequence[Bar], sessions: SessionBook) -> Dict[date, List[datetime]]:
    present: Dict[date, set] = {}
    exch: Dict[date, str] = {}
    for b in bars:
        present.setdefault(b.trading_date, set()).add(b.start)
        exch[b.trading_date] = b.exchange
    return {d: [t for t in sessions.expected_starts(exch[d], d) if t not in present[d]] for d in present}


def replay_symbol(symbol: str, bars: Sequence[Bar], *, split_dates: Sequence[date], unsupported_ca_dates: Sequence[date],
                  spec: ExecutionSpec, sessions: SessionBook, gaps: GapIndex) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    import scanner_v6_bridge as V6B
    from scanner_v6.exit.targets import ACTIVE

    dates, rng = date_index(bars)
    missing = missing_starts_by_date(bars, sessions)
    holdout = spec.folds.final_holdout_start_utc
    stats: Counter = Counter()
    out: List[Dict[str, Any]] = []
    seen_ids = set()
    for di, d in enumerate(dates):
        ws, reset = window_start_index(dates, di, spec.history_sessions, split_dates)
        lo, hi = rng[dates[ws]][0], rng[d][1]
        day_lo = rng[d][0]
        window = bars[lo:hi]
        rows = [b.scanner_row() for b in window]
        n_warm = day_lo - lo
        st = V6B.V6SymbolState.create(symbol, "US", 300, spec.tick)
        if n_warm:
            st.process_new_rows(rows[:n_warm], sl_buffer_ticks=spec.sl_buffer_ticks, tp_offset_ticks=spec.tp_offset_ticks)
        stats["days"] += 1
        stats["split_reset_days"] += int(reset)
        ca_cut = [u for u in unsupported_ca_dates if dates[ws] < u <= d]
        for j in range(n_warm, len(rows)):
            before = len(st._seen_confirmed)
            built = st.process_new_rows([rows[j]], sl_buffer_ticks=spec.sl_buffer_ticks, tp_offset_ticks=spec.tp_offset_ticks)
            confirmed = len(st._seen_confirmed) - before
            stats["decision_bars"] += 1
            prefix = j + 1
            if prefix < spec.min_rows_for_scan:
                stats["confirmed_suppressed_min_rows"] += confirmed
                continue
            stats["confirmed_setups"] += confirmed
            stats["scanner_level_rejections"] += confirmed - len(built)
            for rec in built:
                b = window[j]
                det = rec["details"]
                pools_all = det["pools_snapshot"]
                pools = [p for p in pools_all if p["status"] == ACTIVE]
                decision_ts = b.end
                ident = {"gen": CANDIDATE_GENERATION_VERSION, "instrument_id": b.instrument_id,
                         "decision_ts_utc": decision_ts.isoformat(), "v6_setup_id": det["v6_setup_id"],
                         "setup": rec["setup"], "side": rec["side"]}
                cid = sha256_json(ident)[:32]
                if cid in seen_ids:
                    raise RuntimeError(f"duplicate candidate id {cid} ({symbol} {decision_ts.isoformat()})")
                seen_ids.add(cid)
                in_window_missing = [m for dd in dates[ws:di] for m in missing.get(dd, [])] + \
                                    [m for m in missing.get(d, []) if m < b.start]
                miss_classes = Counter(c for m in in_window_missing for c in gaps.classes_between(m, m + FIVE_MIN))
                feature = {"rr": det["rr"], "tick": det["tick"], "sweep_at": det["sweep_at"], "sweep_low": _dec(det["sweep_low"]),
                           "sweep_high": _dec(det["sweep_high"]), "choch_id": det["choch"], "bos_id": det["bos"],
                           "pattern_id": det["pattern"], "pattern_type": (det["pattern"] or "").split(":")[-1] or None,
                           "pattern_at": det["pattern_at"], "target_pool": det["target_pool"],
                           "target_pool_price": _dec(det["target_pool_price"]), "raw_counts": det["raw_counts"],
                           "pools_total": len(pools_all), "pools_active": len(pools)}
                cand = {
                    "candidate_id": cid, "symbol": symbol, "instrument_id": b.instrument_id, "exchange": b.exchange,
                    "direction": "BUY" if rec["side"] == "long" else "SELL", "side": rec["side"], "setup": rec["setup"],
                    "scanner_strategy": "scanner_v6", "candidate_generation_version": CANDIDATE_GENERATION_VERSION,
                    "v6_setup_id": det["v6_setup_id"], "trading_date": d.isoformat(),
                    "signal_ts_utc": decision_ts.isoformat(), "decision_ts_utc": decision_ts.isoformat(),
                    "decision_bar_start_utc": b.start.isoformat(),
                    "proposed_entry": _dec(rec["price"]), "stop_loss": _dec(rec["stop"]), "take_profit": _dec(rec["target"]),
                    "feature_snapshot": feature, "feature_snapshot_sha256": sha256_json(feature),
                    "pools_snapshot_active": pools,
                    "source_5m": {"decision_bar": b.source_record_id, "window_first": window[0].source_record_id,
                                  "window_rows": prefix, "window_start_date": dates[ws].isoformat(),
                                  "window_sessions": di - ws + 1, "split_reset": reset},
                    "context_15m": "NOT_USED_BY_SCANNER_V6", "context_1h": "NOT_USED_BY_SCANNER_V6",
                    "quote": "UNAVAILABLE_BARS_ONLY",
                    "trade_horizon": {"exit_policy": spec.exit_policy, "flat_by_ny": spec.flat_by_ny.strftime("%H:%M"),
                                      "same_session": True},
                    "input_snapshot_sha256": rows_sha256(rows[:prefix]),
                    "input_window_missing_bars": dict(miss_classes),
                    "unsupported_ca_in_window": [u.isoformat() for u in ca_cut],
                    "partition": "FINAL_HOLDOUT_SEALED" if decision_ts >= holdout else "DEVELOPMENT",
                    "generation_status": "GENERATED",
                }
                out.append(cand)
                stats["candidates"] += 1
    stats["trading_dates"] = len(dates)
    return out, dict(stats)
