"""Phase 1 Stage B2.2 / D1: exact MWCB event windows and symbol-level reopening extensions.

The halt registry (``gap_recovery.DEFAULT_OFFICIAL_HALT_EVENTS``) keeps its global windows (bars wholly inside the
halt). This module adds two narrowly-evidenced ways for a missing bar at the edge of a documented market-wide halt to
be classified ``VERIFIED_MARKET_WIDE_HALT``; it never changes a bar that the registry window already covers and never
applies to anything but v2 per-bar evidence (Cohort 1 legacy evidence is untouched).

* ``GLOBAL_MWCB_PARTIAL_OVERLAP``: the bar ``[b, b+5m)`` overlaps the exact halt ``[trigger, resume)`` (official
  timestamps, no rounding) without lying wholly inside it, AND the bar's entire own trade window is complete evidence
  with zero OHLC-eligible prints. If the bar has raw prints, they may all be ineligible only when the eligibility rules
  were validated on regular-session context (otherwise "zero eligible" is not established).
* ``SYMBOL_REOPENING_EXTENSION``: the bar starts at/after the official resume, ends at/before the symbol's own
  reopening print, and has zero prints of any kind. The reopening print must carry SIP condition ``5`` (re-opening
  print), be reported by the symbol's primary listing exchange, fall within the documented bound (the archived MWCB
  Working Group report: all SPX stocks reopened within 15 minutes of the end of the halt), and no OHLC-eligible print
  may precede it after the trigger. A later first trade on its own never qualifies.

Every decision (promoted or not) carries its reasons and exact evidence references.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)
_NS = 1_000_000_000
REOPENING_CONDITION = "5"
# Archived MWCB Working Group report: "all SPX stocks reopened within 15 minutes of the end of the MWCB Halt".
WG_REOPEN_BOUND = timedelta(minutes=15)
WG_REOPEN_BOUND_SOURCE = ("Report of the MWCB Working Group (archived halts/evidence/mwcb_working_group_report_2021.pdf): "
                          "'all SPX stocks reopened within 15 minutes of the end of the MWCB Halt'")
PRIMARY_EXCHANGE_CODE = {"XNYS": "N", "XNAS": "Q"}          # SIP participant code of the primary listing market
INSTRUMENT_VENUE = {"XNYS": "NYSE", "XNAS": "NASDAQ"}        # venue token in the security-master instrument id
WINDOW_GLOBAL_PARTIAL = "GLOBAL_MWCB_PARTIAL_OVERLAP"
WINDOW_SYMBOL_EXTENSION = "SYMBOL_REOPENING_EXTENSION"


@dataclass(frozen=True)
class MWCBEventWindow:
    event_id: str
    trading_date: str
    trigger_utc: datetime
    resume_utc: datetime
    reopen_bound_utc: datetime
    source_trigger_et: str
    source_resume_et: str
    global_window_utc: Tuple[str, str]
    authority: str
    document_ref: str
    archived_evidence_file: Optional[str]

    def to_json(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("trigger_utc", "resume_utc", "reopen_bound_utc"):
            d[k] = getattr(self, k).isoformat()
        return d


def _ns(dt: datetime) -> int:
    dt = dt.astimezone(UTC)
    return int(dt.replace(microsecond=0).timestamp()) * _NS + dt.microsecond * 1000


def event_window(ev: Any) -> MWCBEventWindow:
    """Exact UTC trigger / resume of a registry MWCB event from its official ET clock times (seconds kept)."""
    if ev.event_type != "MWCB":
        raise ValueError(f"{ev.event_id} is not an MWCB event")
    trig = datetime.fromisoformat(f"{ev.trading_date}T{ev.halt_trigger_et}").replace(tzinfo=NY).astimezone(UTC)
    res = datetime.fromisoformat(f"{ev.trading_date}T{ev.halt_resume_et}").replace(tzinfo=NY).astimezone(UTC)
    if not trig < res:
        raise ValueError(f"{ev.event_id}: trigger {trig} is not before resume {res}")
    return MWCBEventWindow(event_id=ev.event_id, trading_date=ev.trading_date, trigger_utc=trig, resume_utc=res,
                           reopen_bound_utc=res + WG_REOPEN_BOUND, source_trigger_et=ev.halt_trigger_et,
                           source_resume_et=ev.halt_resume_et,
                           global_window_utc=(ev.affected_window_start_utc, ev.affected_window_end_utc),
                           authority=ev.authority, document_ref=ev.document_ref,
                           archived_evidence_file=ev.archived_evidence_file)


def mwcb_event_for_date(trading_date: str, halt_events: Sequence[Any]) -> Optional[MWCBEventWindow]:
    hits = [e for e in halt_events if e.event_type == "MWCB" and e.trading_date == trading_date]
    if len(hits) > 1:
        raise ValueError(f"several MWCB events on {trading_date}: {[e.event_id for e in hits]}")
    return event_window(hits[0]) if hits else None


def bar_overlap(bar_start_utc: datetime, ev: MWCBEventWindow) -> Dict[str, Any]:
    """Exact overlap of the half-open bar with the half-open halt; relation FULL / PARTIAL / NONE."""
    b0 = bar_start_utc.astimezone(UTC)
    b1 = b0 + BAR
    lo, hi = max(b0, ev.trigger_utc), min(b1, ev.resume_utc)
    sec = max(timedelta(0), hi - lo).total_seconds()
    rel = "NONE" if sec == 0 else ("FULL" if ev.trigger_utc <= b0 and b1 <= ev.resume_utc else "PARTIAL")
    return {"bar_start_utc": b0.isoformat(), "bar_end_utc": b1.isoformat(), "overlap_seconds": sec, "relation": rel}


def _conds(tr: Mapping[str, Any]) -> List[str]:
    return [str(c).strip() for c in (tr.get("c") or []) if str(c).strip()]


def _print_ref(tr: Mapping[str, Any]) -> Dict[str, Any]:
    return {"t": tr.get("t"), "ns": tr["ns"], "x": tr.get("x"), "p": tr.get("p"), "s": tr.get("s"), "c": _conds(tr),
            "i": tr.get("i"), "window_index": tr.get("window_index"), "page_index": tr.get("page_index"),
            "page_sha256": tr.get("page_sha256")}


def find_symbol_reopening(trades: Sequence[Mapping[str, Any]], *, exchange: str, ev: MWCBEventWindow,
                          is_eligible: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """The symbol's documented reopening print for this event, or (None, reason). ``trades``: verified, sorted,
    single-symbol trades with ``ns``."""
    code = PRIMARY_EXCHANGE_CODE.get(exchange)
    if code is None:
        return None, f"UNKNOWN_PRIMARY_EXCHANGE_{exchange}"
    t0, r0, rb = _ns(ev.trigger_utc), _ns(ev.resume_utc), _ns(ev.reopen_bound_utc)
    cand = next((t for t in trades if r0 <= t["ns"] < rb and REOPENING_CONDITION in _conds(t)
                 and str(t.get("x")) == code), None)
    if cand is None:
        other = next((t for t in trades if r0 <= t["ns"] < rb and REOPENING_CONDITION in _conds(t)), None)
        if other is not None:
            return None, f"CONDITION_5_PRINT_NOT_FROM_PRIMARY_EXCHANGE(x={other.get('x')})"
        return None, "NO_CONDITION_5_REOPENING_PRINT_WITHIN_DOCUMENTED_BOUND"
    early = next((t for t in trades if t0 <= t["ns"] < cand["ns"] and is_eligible(t)), None)
    if early is not None:
        return None, "OHLC_ELIGIBLE_PRINT_BEFORE_REOPENING_PRINT"
    return {**_print_ref(cand), "et": datetime.fromtimestamp(cand["ns"] // _NS, tz=UTC).astimezone(NY).strftime("%H:%M:%S")
            + f".{cand['ns'] % _NS:09d}", "bound_source": WG_REOPEN_BOUND_SOURCE}, "OK"


def verify_identity(record: Mapping[str, Any], evidence_symbol: str, archive_meta: Mapping[str, Any]) -> List[str]:
    """Identity / association problems (empty list = consistent)."""
    problems = []
    sym = str(record["symbol"])
    if evidence_symbol != sym or archive_meta.get("symbol") != sym:
        problems.append("SYMBOL_MISMATCH")
    if archive_meta.get("interval_id") != record.get("interval_id"):
        problems.append("INTERVAL_MISMATCH")
    exch = str(record.get("exchange"))
    venue = INSTRUMENT_VENUE.get(exch)
    inst = str(record.get("instrument_id") or "")
    if venue is None or not inst.startswith(f"US:{venue}:EQUITY:{sym}#"):
        problems.append("EXCHANGE_OR_INSTRUMENT_MISMATCH")
    return problems


def evaluate_edge_bar(*, record: Mapping[str, Any], bar_summary: Mapping[str, Any], trades: Sequence[Mapping[str, Any]],
                      archive_meta: Mapping[str, Any], evidence_symbol: str, ev: MWCBEventWindow,
                      is_eligible: Any) -> Dict[str, Any]:
    """Decision for one missing bar on an MWCB date that the registry window did not cover."""
    ts = datetime.fromisoformat(record["timestamp_start_utc"]).astimezone(UTC)
    ov = bar_overlap(ts, ev)
    b0, b1 = _ns(ts), _ns(ts + BAR)
    in_bar = [t for t in trades if b0 <= t["ns"] < b1]
    out: Dict[str, Any] = {"symbol": record["symbol"], "exchange": record.get("exchange"),
                           "timestamp_start_utc": ts.isoformat(), "event": ev.to_json(), "overlap": ov,
                           "raw_prints_in_bar": len(in_bar), "eligible_prints_in_bar": sum(1 for t in in_bar if is_eligible(t)),
                           "evidence": {"raw_meta_path": archive_meta.get("raw_gz_path", "").replace(".json.gz", ".meta.json"),
                                        "raw_gz_path": archive_meta.get("raw_gz_path"),
                                        "raw_gz_sha256": archive_meta.get("raw_gz_sha256"),
                                        "raw_payload_sha256": archive_meta.get("raw_payload_sha256"),
                                        "query_fingerprint": archive_meta.get("query_fingerprint")},
                           "promoted": False, "window_type": None, "reasons": []}
    reasons: List[str] = out["reasons"]
    reasons += verify_identity(record, evidence_symbol, archive_meta)
    if record.get("trading_date") != ev.trading_date:
        reasons.append("EVENT_DATE_MISMATCH")
    if not bar_summary.get("covered_by_own_window"):
        reasons.append("BAR_NOT_COVERED_BY_ITS_OWN_TRADE_WINDOW")
    if any(pw.get("pagination_complete") is not True for pw in bar_summary.get("probe_windows") or [{}]):
        reasons.append("TRADE_EVIDENCE_INCOMPLETE")
    if int(bar_summary.get("total_trades") or 0) != len(in_bar):
        reasons.append("BAR_SUMMARY_DIFFERS_FROM_ARCHIVED_TRADES")
    if out["eligible_prints_in_bar"] or int(bar_summary.get("ohlc_eligible_count") or 0):
        reasons.append("OHLC_ELIGIBLE_PRINTS_IN_BAR")
    window: Optional[str] = None
    if ov["relation"] == "FULL":
        reasons.append("BAR_WHOLLY_INSIDE_HALT_USE_GLOBAL_WINDOW")
    elif ov["relation"] == "PARTIAL":
        if in_bar and bar_summary.get("eligibility_rules_validated") is not True:
            reasons.append(f"INELIGIBLE_PRINTS_BUT_RULES_NOT_VALIDATED({bar_summary.get('eligibility_rules_status')})")
        window = WINDOW_GLOBAL_PARTIAL
    else:
        window = WINDOW_SYMBOL_EXTENSION
        if ts < ev.resume_utc:
            reasons.append("BAR_BEFORE_TRIGGER")
        if in_bar:
            reasons.append("PRINTS_IN_BAR_OUTSIDE_THE_HALT")
        reopen, why = find_symbol_reopening(trades, exchange=str(record.get("exchange")), ev=ev, is_eligible=is_eligible)
        out["symbol_reopening"] = reopen
        if reopen is None:
            reasons.append(why)
        elif b1 > reopen["ns"]:
            reasons.append("BAR_ENDS_AFTER_SYMBOL_REOPENING_PRINT")
    if not reasons:
        out["promoted"], out["window_type"] = True, window
    return out
