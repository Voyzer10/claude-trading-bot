"""Deterministic execution of one V6 candidate on RAW REGULAR 5m bars (owner decision D2 + Phase 0 v1 rules).

Order of checks (each failure is recorded, never dropped):
  1. unsupported corporate-action period in the scanner window -> EXCLUDED
  2. decision bar at/after the session close -> EXCLUDED (NO_NEXT_BAR_IN_SESSION); entry bar at/after the flat time ->
     EXCLUDED (ENTRY_AT_OR_AFTER_FLAT_TIME)
  3. next contiguous bar missing -> INVALID_DATA (or RIGHT_CENSORED at the end of the dataset)
  4. entry = that bar's open (NEXT_BAR_OPEN); adverse move from the signal price > 0.5 x signal risk -> EXCLUDED
     (paper Agent 3)
  5. scanner_v6_bridge.revalidate_v6_levels at the executable entry with the decision-time pools -> EXCLUDED on failure
     (RR_BELOW_MIN_AT_ENTRY when only the R:R floor fails). Candidates rejected in 4 or 5 get a hypothetical outcome in
     the separate counterfactual set (structural levels at the executable entry, no R:R floor), never in the baseline.
  6. bar walk from the entry bar: a later bar opening beyond the stop fills at that open (worse); a later bar opening
     beyond the target fills at the target level (never the better open); SL and TP in one bar -> stop first,
     AMBIGUOUS; no exit by the bar ending at the flat time -> TIMEOUT at its close; a missing bar before the exit ->
     INVALID_DATA (outcome unknowable; RIGHT_CENSORED when the dataset ends)
Costs: the approved CostProfile through ``simulator.costs.TransactionCostModel`` on both fills (slippage and spread are
costs, not fill-price moves; Phase 0 section 8.1). R = per-share P&L / |entry - stop| at the executable entry.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..simulator.costs import TransactionCostModel
from ..simulator.models import OrderSide
from .bars import Bar, GapIndex, SessionBook
from .spec import OUTCOME_SOURCE_COUNTERFACTUAL, OUTCOME_SOURCE_SIMULATED, SIMULATOR_VERSION, ExecutionSpec

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
FIVE_MIN = timedelta(minutes=5)
EXECUTED_STATES = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")
ALL_STATES = EXECUTED_STATES + ("INVALID_DATA", "RIGHT_CENSORED", "EXCLUDED", "SEALED_HOLDOUT")


def flat_time_utc(spec: ExecutionSpec, sessions: SessionBook, exchange: str, day) -> Tuple[datetime, datetime]:
    """(flat time, session close) in UTC: min(15:55 New York, the regular close)."""
    _open, close = sessions.bounds(exchange, day)
    flat = datetime.combine(day, spec.flat_by_ny, tzinfo=NY).astimezone(UTC)
    return min(flat, close), close


def _sign(side: str) -> int:
    return 1 if side == "long" else -1


def walk(bars: Sequence[Bar], entry_idx: int, *, side: str, entry: Decimal, stop: Decimal, target: Decimal,
         flat: datetime, gaps: GapIndex, data_end: datetime) -> Dict[str, Any]:
    """Bar walk from the entry bar. Returns exit facts or an INVALID_DATA / RIGHT_CENSORED status."""
    long_ = side == "long"
    prev_end = bars[entry_idx].start
    hi = lo = entry
    for k in range(entry_idx, len(bars)):
        b = bars[k]
        if b.start != prev_end:
            return {"status": "INVALID_DATA", "reason": "MISSING_BAR_IN_PATH",
                    "missing_from_utc": prev_end.isoformat(), "missing_to_utc": b.start.isoformat(),
                    "gap_classes": list(gaps.classes_between(prev_end, b.start))}
        if b.end > flat:
            break
        first = k == entry_idx
        px: Optional[Decimal] = None
        reason = None
        if not first and (b.open <= stop if long_ else b.open >= stop):
            px, reason = b.open, "STOP_GAP"
        elif not first and (b.open >= target if long_ else b.open <= target):
            px, reason = target, "TARGET_GAP_AT_LEVEL"
        else:
            sl_hit = b.low <= stop if long_ else b.high >= stop
            tp_hit = b.high >= target if long_ else b.low <= target
            if sl_hit and tp_hit:
                px, reason = stop, "AMBIGUOUS_STOP_FIRST"
            elif sl_hit:
                px, reason = stop, "STOP"
            elif tp_hit:
                px, reason = target, "TARGET"
        hi, lo = max(hi, b.high), min(lo, b.low)
        if px is None and b.end == flat:
            px, reason = b.close, "TIMEOUT"
        if px is not None:
            return {"status": "EXITED", "exit_reason": reason, "exit_price": px, "exit_idx": k, "max_high": hi,
                    "min_low": lo, "bars_held": k - entry_idx + 1}
        prev_end = b.end
    if prev_end >= data_end:
        return {"status": "RIGHT_CENSORED", "reason": "DATASET_ENDS_BEFORE_OUTCOME", "last_bar_end_utc": prev_end.isoformat()}
    return {"status": "INVALID_DATA", "reason": "MISSING_BAR_IN_PATH", "missing_from_utc": prev_end.isoformat(),
            "missing_to_utc": flat.isoformat(), "gap_classes": list(gaps.classes_between(prev_end, flat))}


def costs_and_r(*, side: str, entry: Decimal, stop: Decimal, exit_px: Decimal, model: TransactionCostModel) -> Dict[str, Any]:
    sg = _sign(side)
    risk = abs(entry - stop)
    one = Decimal("1")
    c1 = model.compute(side=OrderSide.BUY if side == "long" else OrderSide.SELL, raw_price=entry, quantity=one, multiplier=one)
    c2 = model.compute(side=OrderSide.SELL if side == "long" else OrderSide.BUY, raw_price=exit_px, quantity=one,
                       multiplier=one)
    gross = (exit_px - entry) * sg
    spread, slip = c1.spread_cost + c2.spread_cost, c1.slippage_cost + c2.slippage_cost
    fees, tax = c1.fee_cost + c2.fee_cost, c1.tax_cost + c2.tax_cost
    total = c1.total_cost + c2.total_cost
    return {"risk_per_share": str(risk), "gross_pnl_per_share": str(gross), "net_pnl_per_share": str(gross - total),
            "spread_cost_per_share": str(spread), "slippage_cost_per_share": str(slip),
            "commission_per_share": str(fees), "other_fees_per_share": str(tax), "total_cost_per_share": str(total),
            "gross_r": str(gross / risk), "spread_cost_r": str(spread / risk), "slippage_cost_r": str(slip / risk),
            "commission_r": str(fees / risk), "other_fees_r": str(tax / risk), "cost_r": str(total / risk),
            "net_r": str((gross - total) / risk)}


def _state_from(exit_reason: str, net_r: Decimal) -> str:
    if exit_reason == "TIMEOUT":
        return "TIMEOUT"
    if exit_reason == "AMBIGUOUS_STOP_FIRST":
        return "AMBIGUOUS"
    return "POSITIVE" if net_r > 0 else ("NEGATIVE" if net_r < 0 else "NEUTRAL")


def _trade(cand: Mapping[str, Any], bars: Sequence[Bar], entry_idx: int, levels: Mapping[str, Decimal], flat: datetime,
           gaps: GapIndex, data_end: datetime, model: TransactionCostModel) -> Dict[str, Any]:
    side = cand["side"]
    w = walk(bars, entry_idx, side=side, entry=levels["entry"], stop=levels["stop"], target=levels["target"], flat=flat,
             gaps=gaps, data_end=data_end)
    eb = bars[entry_idx]
    base = {"entry_ts_utc": eb.start.isoformat(), "entry_price": str(levels["entry"]), "stop_loss": str(levels["stop"]),
            "take_profit": str(levels["target"]), "entry_bar": eb.source_record_id, "rr_at_entry": levels["rr"],
            "revalidation_entry_price": levels["revalidation_entry"]}
    if w["status"] != "EXITED":
        return {**base, "outcome_state": w["status"], "outcome_reason": w["reason"],
                "detail": {k: v for k, v in w.items() if k not in ("status", "reason")}}
    xb = bars[w["exit_idx"]]
    cr = costs_and_r(side=side, entry=levels["entry"], stop=levels["stop"], exit_px=w["exit_price"], model=model)
    risk = abs(levels["entry"] - levels["stop"])
    sg = _sign(side)
    fav = (w["max_high"] - levels["entry"]) if sg > 0 else (levels["entry"] - w["min_low"])
    adv = (w["min_low"] - levels["entry"]) if sg > 0 else (levels["entry"] - w["max_high"])
    net = Decimal(cr["net_r"])
    return {**base, **cr, "outcome_state": _state_from(w["exit_reason"], net), "exit_reason": w["exit_reason"],
            "exit_ts_utc": xb.end.isoformat(), "exit_price": str(w["exit_price"]), "exit_bar": xb.source_record_id,
            "bars_held": w["bars_held"], "holding_minutes": int((xb.end - eb.start).total_seconds() // 60),
            "mfe_r": str(fav / risk), "mae_r": str(adv / risk), "label_available_ts_utc": xb.end.isoformat(),
            "label_end_ts_utc": xb.end.isoformat()}


def _levels(exec_px: Decimal, reval: Mapping[str, Any]) -> Dict[str, Any]:
    """Fill = the actual next-bar open (never rounded); SL/TP and the R:R decision come from the bridge's revalidation,
    which evaluates the entry on the tick grid (``revalidation_entry``)."""
    return {"entry": exec_px, "stop": Decimal(repr(reval["stop"])), "target": Decimal(repr(reval["target"])),
            "rr": reval["rr"], "revalidation_entry": str(Decimal(repr(reval["entry"])))}


def simulate(cand: Mapping[str, Any], day_bars: Sequence[Bar], dec_idx: int, *, spec: ExecutionSpec,
             sessions: SessionBook, gaps: GapIndex, data_end: datetime) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """(outcome record, counterfactual record or None) for one DEVELOPMENT candidate."""
    import scanner_v6_bridge as V6B

    dec = day_bars[dec_idx]
    if dec.end.isoformat() != cand["decision_ts_utc"]:
        raise ValueError(f"{cand['candidate_id']}: decision bar mismatch")
    rec: Dict[str, Any] = {"candidate_id": cand["candidate_id"], "symbol": cand["symbol"], "side": cand["side"],
                           "setup": cand["setup"], "decision_ts_utc": cand["decision_ts_utc"],
                           "trading_date": cand["trading_date"], "simulator_version": SIMULATOR_VERSION,
                           "source": OUTCOME_SOURCE_SIMULATED, "proposed_entry": cand["proposed_entry"],
                           "signal_stop_loss": cand["stop_loss"], "signal_take_profit": cand["take_profit"]}

    def done(state: str, reason: str, **kw: Any) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        return {**rec, "outcome_state": state, "outcome_reason": reason, **kw}, None

    if cand["unsupported_ca_in_window"]:
        return done("EXCLUDED", "UNSUPPORTED_CA_PERIOD", detail={"ex_dates": cand["unsupported_ca_in_window"]})
    flat, close = flat_time_utc(spec, sessions, dec.exchange, dec.trading_date)
    if dec.end >= close:
        return done("EXCLUDED", "NO_NEXT_BAR_IN_SESSION")
    if dec.end >= flat:
        return done("EXCLUDED", "ENTRY_AT_OR_AFTER_FLAT_TIME")
    nxt = dec_idx + 1
    if nxt >= len(day_bars) or day_bars[nxt].start != dec.end:
        if dec.end >= data_end:
            return done("RIGHT_CENSORED", "DATASET_ENDS_BEFORE_ENTRY")
        to = day_bars[nxt].start if nxt < len(day_bars) else dec.end + FIVE_MIN
        return done("INVALID_DATA", "MISSING_ENTRY_BAR", detail={"gap_classes": list(gaps.classes_between(dec.end, to))})
    exec_px = day_bars[nxt].open
    sig, sl0 = Decimal(cand["proposed_entry"]), Decimal(cand["stop_loss"])
    risk0 = abs(sig - sl0)
    adverse = (exec_px - sig) if cand["side"] == "long" else (sig - exec_px)
    adverse_r = adverse / risk0 if risk0 > 0 else None
    rec.update({"executable_entry_price": str(exec_px), "adverse_gap_r": None if adverse_r is None else str(adverse_r)})
    f = cand["feature_snapshot"]
    reval, why = V6B.revalidate_v6_levels(cand["pools_snapshot_active"], cand["side"], float(exec_px), float(f["sweep_low"]),
                                         float(f["sweep_high"]), spec.tick, spec.sl_buffer_ticks, spec.tp_offset_ticks,
                                         float(spec.min_reward_risk))
    levels = None if reval is None else _levels(exec_px, reval)
    model = TransactionCostModel(spec.cost_profile)

    def counterfactual(of: str) -> Dict[str, Any]:
        # Hypothetical: the structural levels at the executable entry without the R:R floor (min_rr=0); never part of
        # the baseline. NOT_SIMULATABLE when no valid level set exists (entry beyond the stop, no opposing pool).
        cf_lv, cf_why = V6B.revalidate_v6_levels(cand["pools_snapshot_active"], cand["side"], float(exec_px),
                                                 float(f["sweep_low"]), float(f["sweep_high"]), spec.tick,
                                                 spec.sl_buffer_ticks, spec.tp_offset_ticks, 0.0)
        base = {**rec, "source": OUTCOME_SOURCE_COUNTERFACTUAL, "counterfactual_of": of, "counterfactual_min_rr": "0"}
        if cf_lv is None:
            return {**base, "outcome_state": "NOT_SIMULATABLE", "outcome_reason": cf_why}
        return {**base, **_trade(cand, day_bars, nxt, _levels(exec_px, cf_lv), flat, gaps, data_end, model)}

    if risk0 > 0 and adverse > spec.adverse_gap_max_r * risk0:
        out, _ = done("EXCLUDED", "ADVERSE_GAP_EXCEEDS_MAX")
        return out, counterfactual("ADVERSE_GAP_EXCEEDS_MAX")
    if levels is None:
        rr_only = bool(why) and "below minimum" in why
        out, _ = done("EXCLUDED", "RR_BELOW_MIN_AT_ENTRY" if rr_only else "LEVEL_REVALIDATION_FAILED",
                      detail={"message": why})
        return out, counterfactual(out["outcome_reason"])
    return {**rec, **_trade(cand, day_bars, nxt, levels, flat, gaps, data_end, model)}, None


def executed(o: Mapping[str, Any]) -> bool:
    return o.get("outcome_state") in EXECUTED_STATES
