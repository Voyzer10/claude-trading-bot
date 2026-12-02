"""Phase 1 Stage B2.1: independent, read-only audit of the Cohort 2 trade-evidence retrieval.

Reads a finished gap-recovery output (``--evidence-dir``), re-verifies every archived hash, recomputes the facts that
the generated reports state (from the raw trade pages, not from the summaries), and writes NEW files only:

* ``reports/B2_1_audit_facts.json``                       machine-readable facts behind every number below
* ``reports/B2_1_evidence_dependency_manifest.json``      archived primary sources the classifications cite
* ``reports/phase1_priority4_gap_recovery_report.b2_1.md`` versioned replacement of the stale Markdown report
* ``reports/B2_1_INDEPENDENT_AUDIT.md``                   the audit

No network access, no classification is changed, no existing file is written: an output that already exists is
refused, and so is any output path inside a ``pilot_sip_*`` directory.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
AUDIT_VERSION = "b2_1-independent-audit-v1"
OUT_NAMES = {
    "facts": "B2_1_audit_facts.json",
    "deps": "B2_1_evidence_dependency_manifest.json",
    "report_v2": "phase1_priority4_gap_recovery_report.b2_1.md",
    "audit": "B2_1_INDEPENDENT_AUDIT.md",
}
REOPEN_CONDITIONS = {"5": "re-opening print", "O": "opening print", "Q": "official open"}
# Cohort-2 MWCB event-edge candidates named in the B2.1 request (symbol, ET bar start).
EDGE_CANDIDATES: Tuple[Tuple[str, str], ...] = (
    ("CRM", "2020-03-09T09:45"), ("CRM", "2020-03-09T09:50"), ("CVX", "2020-03-09T09:45"),
    ("DIS", "2020-03-09T09:45"), ("LLY", "2020-03-09T09:45"), ("LLY", "2020-03-09T09:50"),
    ("T", "2020-03-09T09:45"), ("CVX", "2020-03-12T09:50"), ("UPS", "2020-03-12T09:50"),
    ("BKNG", "2020-03-16T09:30"),
)
MCD_CANDIDATE = ("MCD", "2023-01-24T09:35")
# Sentences of the archived MWCB Working Group report that carry the official trigger / reopening times.
MWCB_REPORT_QUOTES = (
    "At 9:34:13 a.m., SPX crossed the 7% threshold",
    "primary exchanges at 9:49:13 a.m.",
    "At 9:35:44 a.m., SPX",
    "on primary exchanges at 9:50:44 a.m.",
    "1 MWCB threshold of 7% down was crossed at 9:30:01 a.m.",
    "auctions began on primary listing exchanges at 9:45:01 a.m.",
    "threshold at 12:56:17 p.m.",
    "1:11:17 p.m.",
    "all SPX stocks reopened within 15 minutes of the end of the MWCB",
)


# --------------------------------------------------------------------------------------------------- helpers
def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _ny(ns: int) -> str:
    dt = datetime.fromtimestamp(ns // 1_000_000_000, tz=UTC).astimezone(NY)
    return dt.strftime("%H:%M:%S") + "." + f"{ns % 1_000_000_000:09d}"[:3]


def _conds(tr: Mapping[str, Any]) -> List[str]:
    return [str(c).strip() for c in (tr.get("c") or []) if str(c).strip()]


def _session(ts_utc: datetime) -> str:
    t = ts_utc.astimezone(NY)
    hm = t.hour * 60 + t.minute
    return "PRE_MARKET" if hm < 570 else ("REGULAR" if hm < 960 else "POST_MARKET")


def refuse_output(path: Path) -> None:
    """Outputs must be new files, never inside a pilot dataset."""
    if any(part.lower().startswith("pilot_sip_") for part in path.resolve().parts):
        raise ValueError(f"refusing to write inside a pilot_sip_* directory: {path}")
    if path.exists():
        raise FileExistsError(f"refusing to overwrite existing file: {path}")


def _rel(p: Path, root: Path) -> str:
    try:
        return str(p.resolve().relative_to(root.resolve())).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")


# --------------------------------------------------------------------------------------------------- evidence
def load_trade_rows(ev_dir: Path, interval_id: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    """(meta, unique trades with 'ns' sorted by time, verification) for one v2 archive; hashes are re-checked."""
    from .trade_evidence import parse_trade_ts_ns

    meta_p = ev_dir / "trade_evidence" / f"{interval_id}.v2.meta.json"
    gz_p = ev_dir / "trade_evidence" / f"{interval_id}.v2.json.gz"
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    gz = gz_p.read_bytes()
    raw = gzip.decompress(gz)
    payload = json.loads(raw)
    ver = {"gz_sha256_ok": hashlib.sha256(gz).hexdigest() == meta.get("raw_gz_sha256"),
           "payload_sha256_ok": hashlib.sha256(raw).hexdigest() == meta.get("raw_payload_sha256"),
           "pages": 0, "page_sha256_ok": 0, "incomplete_windows": 0}
    by_key: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    for w in payload.get("windows") or []:
        ver["incomplete_windows"] += 0 if w.get("pagination_complete") else 1
        w0 = parse_trade_ts_ns(str(w["start_utc"]).replace("+00:00", "Z"))
        w1 = parse_trade_ts_ns(str(w["end_utc"]).replace("+00:00", "Z"))
        for pg in w.get("pages") or []:
            ver["pages"] += 1
            ver["page_sha256_ok"] += int(hashlib.sha256(_canon(pg.get("body"))).hexdigest() == pg.get("body_sha256"))
            for tr in ((pg.get("body") or {}).get("trades") or {}).get(payload["symbol"]) or []:
                ns = parse_trade_ts_ns(tr["t"])
                if w0 <= ns < w1:
                    by_key.setdefault((ns, str(tr.get("x")), str(tr.get("i"))), {**tr, "ns": ns})
    return meta, sorted(by_key.values(), key=lambda r: (r["ns"], str(r.get("x")), str(r.get("i")))), ver


def _bar_ns(ts_utc_iso: str) -> Tuple[int, int]:
    from .trade_evidence import parse_trade_ts_ns

    b0 = parse_trade_ts_ns(ts_utc_iso.replace("+00:00", "Z"))
    return b0, b0 + 300 * 1_000_000_000


def verify_all_evidence(ev_dir: Path) -> Dict[str, Any]:
    """Re-check every archived hash (trade v2 archives, bar re-query archives, control) without using summaries."""
    tr: Dict[str, Any] = {"archives": 0, "gz_sha256_ok": 0, "payload_sha256_ok": 0, "pages": 0, "page_sha256_ok": 0,
          "incomplete_windows": 0, "requests_made_sum": 0, "rejected_previous_evidence": 0}
    for meta_p in sorted((ev_dir / "trade_evidence").glob("*.v2.meta.json")):
        iid = meta_p.name[: -len(".v2.meta.json")]
        meta, _rows, ver = load_trade_rows(ev_dir, iid)
        tr["archives"] += 1
        tr["gz_sha256_ok"] += int(ver["gz_sha256_ok"])
        tr["payload_sha256_ok"] += int(ver["payload_sha256_ok"])
        tr["pages"] += ver["pages"]
        tr["page_sha256_ok"] += ver["page_sha256_ok"]
        tr["incomplete_windows"] += ver["incomplete_windows"]
        tr["requests_made_sum"] += int(meta.get("requests_made") or 0)
        tr["rejected_previous_evidence"] += int(bool(meta.get("rejected_previous_evidence")))
    bars: Dict[str, Any] = {"archives": 0, "gz_sha256_ok": 0, "payload_sha256_ok": 0, "pages_fetched_sum": 0,
            "pagination_incomplete": 0, "returned_rows": 0, "retrieved_first_utc": None, "retrieved_last_utc": None}
    times: List[str] = []
    for meta_p in sorted((ev_dir / "raw" / "bars_recovery").glob("*.meta.json")):
        m = json.loads(meta_p.read_text(encoding="utf-8"))
        gz_p = meta_p.with_name(meta_p.name.replace(".meta.json", ".json.gz"))
        gz = gz_p.read_bytes()
        bars["archives"] += 1
        bars["gz_sha256_ok"] += int(hashlib.sha256(gz).hexdigest() == m.get("raw_gz_sha256"))
        bars["payload_sha256_ok"] += int(hashlib.sha256(gzip.decompress(gz)).hexdigest() == m.get("raw_payload_sha256"))
        bars["pages_fetched_sum"] += int(m.get("pages_fetched") or 0)
        bars["pagination_incomplete"] += 0 if m.get("pagination_complete") else 1
        bars["returned_rows"] += int(m.get("returned_total_rows") or 0)
        times.append(str(m.get("retrieved_at_utc")))
    if times:
        bars["retrieved_first_utc"], bars["retrieved_last_utc"] = min(times), max(times)
    ctrl: Dict[str, Any] = {"present": False}
    cm = ev_dir / "trade_evidence" / "CONTROL_PG_2022-01-26_1505.meta.json"
    if cm.is_file():
        m = json.loads(cm.read_text(encoding="utf-8"))
        gz = (ev_dir / "trade_evidence" / "CONTROL_PG_2022-01-26_1505.json.gz").read_bytes()
        ctrl = {"present": True, "pages_fetched": m.get("pages_fetched"), "pagination_complete": m.get("pagination_complete"),
                "gz_sha256_ok": hashlib.sha256(gz).hexdigest() == m.get("raw_gz_sha256"),
                "payload_sha256_ok": hashlib.sha256(gzip.decompress(gz)).hexdigest() == m.get("raw_payload_sha256"),
                "total_trades": m.get("total_trades"), "ohlc_eligible_count": m.get("ohlc_eligible_count"),
                "window_utc": m.get("window_utc"), "has_request_id": "request_id" in json.dumps(m),
                "has_page_sha256": "page_sha256" in json.dumps(m) or "body_sha256" in json.dumps(m),
                "has_retrieved_at": "retrieved_at_utc" in m,
                "meta_mtime_utc": datetime.fromtimestamp(cm.stat().st_mtime, tz=UTC).isoformat()}
    return {"trade_evidence_v2": tr, "bars_recovery": bars, "control": ctrl}


# --------------------------------------------------------------------------------------------------- analyses
def classification_reconciliation(summary: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
                                  inventory_report: Mapping[str, Any], intervals: Mapping[str, Mapping[str, Any]],
                                  md_text: str, cohort_symbols: Sequence[str]) -> Dict[str, Any]:
    det_counts = Counter(r["classification"] for r in records)
    det_by_sym: Dict[str, Counter] = defaultdict(Counter)
    kind = Counter()
    for r in records:
        det_by_sym[r["symbol"]][r["classification"]] += 1
        iv = intervals[r["interval_id"]]
        k = ("FULL_WINDOW" if iv["full_window_covered"]
             else "OWN_SLICE" if r["timestamp_start_utc"] in (iv.get("per_bar") or {}) else "INTERVAL_LEVEL_ONLY")
        kind[(r["classification"], k)] += 1
    nonzero = {k: v for k, v in summary["counts"].items() if v}
    md_rows = {}
    for line in md_text.splitlines():
        if line.startswith("| `"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if cells[0].strip("`") in CLASS_ORDER:
                md_rows[cells[0].strip("`")] = int(cells[1])
    foreign = foreign_tickers(md_text, cohort_symbols)
    inv_by_sym = {s["symbol"]: s["inventory_missing_bars"] for s in inventory_report["by_symbol"]["symbols"]}
    return {
        "summary_counts_nonzero": nonzero,
        "detailed_counts": dict(det_counts),
        "summary_equals_detailed": {k: v for k, v in det_counts.items()} == nonzero,
        "summary_by_symbol_equals_detailed": all(dict(det_by_sym[s]) == summary["by_symbol"].get(s, {}) for s in det_by_sym),
        "inventory_total": inventory_report["total_missing_bars"], "detailed_total": len(records),
        "inventory_by_symbol_equals_detailed": all(inv_by_sym.get(s, 0) == sum(c.values()) for s, c in det_by_sym.items()),
        "md_table_rows": md_rows,
        "md_rows_missing": {k: v for k, v in nonzero.items() if k not in md_rows},
        "md_foreign_symbols_named": foreign,
        "by_symbol": {s: dict(sorted(det_by_sym[s].items())) for s in sorted(det_by_sym)},
        "evidence_kind": {f"{c}|{k}": n for (c, k), n in sorted(kind.items())},
    }


def foreign_tickers(text: str, cohort_symbols: Sequence[str]) -> List[str]:
    """Known pilot tickers named as whole words in ``text`` that are not in the audited cohort."""
    words = {w.strip("(),:;.`*") for w in text.replace("/", " ").split()}
    return sorted(w for w in words if w in _KNOWN_TICKERS and w not in cohort_symbols)


# Tickers that can appear in narrative text; used only to flag symbols that are not in the audited cohort.
_KNOWN_TICKERS = frozenset(
    "AAPL MSFT NVDA AMZN GOOGL ADBE TSLA AVGO COST AMD JPM V MA UNH HD PG JNJ XOM WMT BAC AMGN BKNG CME CSCO INTC "
    "ISRG NFLX PEP QCOM SBUX CAT CRM CVX DIS GS KO LLY MCD T UPS".split())


def no_trade_reconciliation(ev_dir: Path, records: Sequence[Mapping[str, Any]],
                            intervals: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """Recompute every VERIFIED_NO_TRADE bar from the raw pages: prints, condition I, size, eligibility."""
    from .trade_evidence import _eligible

    want: Dict[str, List[str]] = defaultdict(list)
    for r in records:
        if r["classification"] == "VERIFIED_NO_TRADE":
            want[r["interval_id"]].append(r["timestamp_start_utc"])
    per_sym: Dict[str, Counter] = defaultdict(Counter)
    non_i_hist: Dict[str, Counter] = defaultdict(Counter)
    excl_reason: Dict[str, Counter] = defaultdict(Counter)
    rules: Dict[str, Counter] = defaultdict(Counter)
    summary_mismatch = 0
    from .gap_recovery import NON_OHLC_UPDATE_TRADE_CONDITIONS as EXCL
    for iid, bars in sorted(want.items()):
        _meta, rows, _ver = load_trade_rows(ev_dir, iid)
        sym = intervals[iid]["symbol"]
        rules[sym][intervals[iid]["rules_validation"]["status"]] += 1
        rules[sym]["context_bars_checked"] += intervals[iid]["rules_validation"]["context_bars_checked"]
        for ts in bars:
            b0, b1 = _bar_ns(ts)
            in_bar = [t for t in rows if b0 <= t["ns"] < b1]
            c = per_sym[sym]
            c["bars"] += 1
            c["raw_prints"] += len(in_bar)
            for t in in_bar:
                cs = _conds(t)
                has_i = "I" in cs
                big = int(t.get("s") or 0) >= 100
                c["cond_I"] += has_i
                c["no_cond_I"] += not has_i
                c["size_ge_100"] += big
                c["I_and_size_ge_100"] += has_i and big
                c["noI_and_size_lt_100"] += (not has_i) and not big
                c["eligible"] += _eligible(t)
                if not has_i:
                    non_i_hist[sym][",".join(cs) or "<NONE>"] += 1
                    for code in sorted(set(cs) & EXCL):
                        excl_reason[sym][code] += 1
            pb = intervals[iid]["per_bar"][ts]
            summary_mismatch += int(pb["total_trades"] != len(in_bar) or pb["ohlc_eligible_count"] != 0)
            c["bars_zero_raw_prints"] += len(in_bar) == 0
    return {"per_symbol": {s: dict(c) for s, c in sorted(per_sym.items())},
            "non_I_condition_sets": {s: dict(h.most_common()) for s, h in sorted(non_i_hist.items())},
            "non_I_excluding_codes": {s: dict(h.most_common()) for s, h in sorted(excl_reason.items())},
            "rules_validation_of_intervals": {s: dict(c) for s, c in sorted(rules.items())},
            "bars_where_report_summary_disagrees_with_raw": summary_mismatch}


def _ctx_str(d: Mapping[str, Any]) -> str:
    t = datetime.fromisoformat(d["bar_utc"])
    return (f"{_session(t)} {t.astimezone(NY):%H:%M} ET bar H/L {d['bar_high']}/{d['bar_low']} vs eligible "
            f"max/min {d['eligible_max']}/{d['eligible_min']} ({d['eligible_trades']} eligible)")


def rules_failure_analysis(intervals: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    by_session = Counter()
    regular_reasons = Counter()
    failed_intervals: List[Dict[str, Any]] = []
    for iid, iv in sorted(intervals.items()):
        rv = iv["rules_validation"]
        if rv["status"] != "FAILED":
            continue
        bad = [d for d in rv["details"] if not d["consistent"]]
        sess = sorted({_session(datetime.fromisoformat(d["bar_utc"])) for d in bad})
        for d in bad:
            s = _session(datetime.fromisoformat(d["bar_utc"]))
            by_session[s] += 1
            if s == "REGULAR":
                regular_reasons["NO_ELIGIBLE_TRADES" if not d["eligible_trades"] else
                                "HIGH_MISMATCH" if d["eligible_max"] != d["bar_high"] else "LOW_MISMATCH"] += 1
        failed_intervals.append({"interval_id": iid, "inconsistent_context_bars": len(bad),
                                 "consistent_context_bars": rv["consistent"], "sessions_of_failures": sess,
                                 "details": bad, "summary": [_ctx_str(d) for d in bad]})
    only_ext = sum(1 for f in failed_intervals if "REGULAR" not in f["sessions_of_failures"])
    return {"failed_intervals": len(failed_intervals), "failed_only_on_extended_hours_context": only_ext,
            "failed_on_regular_session_context": len(failed_intervals) - only_ext,
            "inconsistent_context_bars_by_session": dict(by_session),
            "regular_session_failure_reasons": dict(regular_reasons), "intervals": failed_intervals,
            "status_counts": dict(Counter(iv["rules_validation"]["status"] for iv in intervals.values()))}


def _print_str(t: Mapping[str, Any]) -> str:
    return f"{_ny(t['ns'])} ET x={t.get('x')} p={t.get('p')} s={t.get('s')} c={','.join(_conds(t)) or '(none)'}"


def mwcb_reopen_table(ev_dir: Path, records: Sequence[Mapping[str, Any]], intervals: Mapping[str, Mapping[str, Any]],
                      halt_events: Sequence[Any]) -> List[Dict[str, Any]]:
    """Per MWCB date and symbol: the symbol's first re-open/open print after the trigger (from its own archived
    window) next to the bars it is missing, to test that missing post-halt bars line up with late reopening."""
    from .trade_evidence import _eligible

    out = []
    for ev in halt_events:
        if ev.event_type != "MWCB":
            continue
        trig_ns = int(datetime.fromisoformat(f"{ev.trading_date}T{ev.halt_trigger_et}").replace(tzinfo=NY).timestamp()) * 10**9
        for iid, iv in sorted(intervals.items()):
            if iv["trading_date"] != ev.trading_date:
                continue
            _m, rows, _v = load_trade_rows(ev_dir, iid)
            post = [t for t in rows if t["ns"] >= trig_ns]
            rp = next((t for t in post if {"5", "O"} & set(_conds(t))), None)
            fe = next((t for t in post if _eligible(t)), None)
            recs = [r for r in records if r["interval_id"] == iid]
            halt_bars = [r for r in recs if r["classification"] == "VERIFIED_MARKET_WIDE_HALT"]
            prints_in_halt_bars = 0
            for r in halt_bars:
                b0, b1 = _bar_ns(r["timestamp_start_utc"])
                prints_in_halt_bars += sum(1 for t in rows if b0 <= t["ns"] < b1)
            # after the registry window, a bar should be missing iff it ends at or before the symbol's re-open print
            w_end = datetime.fromisoformat(ev.affected_window_end_utc).astimezone(UTC)
            missing_after = {r["timestamp_start_utc"] for r in recs
                             if datetime.fromisoformat(r["timestamp_start_utc"]).astimezone(UTC) >= w_end}
            required = set()
            if rp is not None:
                b = w_end
                while _bar_ns(b.isoformat())[1] <= rp["ns"]:
                    required.add(b.isoformat())
                    b += timedelta(minutes=5)
            out.append({"date": ev.trading_date, "symbol": iv["symbol"], "exchange": recs[0]["exchange"] if recs else None,
                        "interval_id": iid, "window_end_et": datetime.fromisoformat(iv["windows"][0]["end_utc"]).astimezone(NY).strftime("%H:%M"),
                        "first_reopen_print": _print_str(rp) if rp else None,
                        "first_eligible_print_after_trigger": _ny(fe["ns"]) if fe else None,
                        "missing_bars": [f"{r['timestamp_start_ny'][11:16]} {r['classification']}" for r in recs],
                        "raw_prints_in_halt_bars": prints_in_halt_bars,
                        "missing_before_trigger": [r["timestamp_start_ny"][11:16] for r in recs
                                                   if _bar_ns(r["timestamp_start_utc"])[0] < trig_ns],
                        "post_window_alignment": (rp is not None and missing_after == required)})
    return out


def _find_record(records: Sequence[Mapping[str, Any]], sym: str, et: str) -> Optional[Mapping[str, Any]]:
    for r in records:
        if r["symbol"] == sym and r["timestamp_start_ny"].startswith(et):
            return r
    return None


def edge_candidate_review(ev_dir: Path, records: Sequence[Mapping[str, Any]],
                          intervals: Mapping[str, Mapping[str, Any]], halt_events: Sequence[Any],
                          candidates: Sequence[Tuple[str, str]]) -> List[Dict[str, Any]]:
    from .gap_recovery import match_official_halt_event

    out = []
    missing_by_bar: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for r in records:
        missing_by_bar[(r["trading_date"], r["timestamp_start_utc"])].append(r["symbol"])
    for sym, et in candidates:
        rec = _find_record(records, sym, et)
        if rec is None:
            out.append({"symbol": sym, "bar_et": et, "found": False})
            continue
        iv = intervals[rec["interval_id"]]
        ts = rec["timestamp_start_utc"]
        b0 = datetime.fromisoformat(ts).astimezone(UTC)
        b1 = b0 + timedelta(minutes=5)
        ev = next((e for e in halt_events if e.trading_date == rec["trading_date"]), None)
        _meta, rows, _ver = load_trade_rows(ev_dir, rec["interval_id"])
        bn0, bn1 = _bar_ns(ts)
        in_bar = [t for t in rows if bn0 <= t["ns"] < bn1]
        item: Dict[str, Any] = {
            "found": True, "symbol": sym, "exchange": rec["exchange"], "trading_date": rec["trading_date"],
            "bar_et": f"[{b0.astimezone(NY):%H:%M}, {b1.astimezone(NY):%H:%M}) ET",
            "bar_utc": f"[{b0:%H:%M}, {b1:%H:%M}) UTC", "interval_id": rec["interval_id"],
            "classification": rec["classification"], "reason_text": rec["evidence_details"].get("reason"),
            "raw_prints_in_bar": len(in_bar), "window_kind": iv["windows"][0]["kind"],
            "pagination_complete": all(w["pagination_complete"] for w in iv["windows"]),
            "rules_status": iv["rules_validation"]["status"],
            "rules_failing_context": [f"{_session(datetime.fromisoformat(d['bar_utc']))} "
                                      f"{datetime.fromisoformat(d['bar_utc']).astimezone(NY):%H:%M} ET "
                                      f"eligible={d['eligible_trades']}"
                                      for d in iv["rules_validation"]["details"] if not d["consistent"]],
            "registry_match": None, "event": None,
            "cohort_symbols_missing_same_bar": sorted(missing_by_bar[(rec["trading_date"], ts)]),
        }
        item["registry_match"] = getattr(match_official_halt_event(symbol=sym, timestamp_start_utc=b0,
                                                                   halt_events=halt_events), "event_id", None)
        before = [t for t in rows if t["ns"] < bn0]
        after = [t for t in rows if t["ns"] >= bn0]
        item["last_print_before_bar"] = _print_str(before[-1]) if before else None
        item["first_print_from_bar_start"] = _print_str(after[0]) if after else None
        item["context_bars"] = [_ctx_str(d) for d in iv["rules_validation"]["details"]]
        if ev is not None:
            trig = datetime.fromisoformat(f"{ev.trading_date}T{ev.halt_trigger_et}").replace(tzinfo=NY)
            res = datetime.fromisoformat(f"{ev.trading_date}T{ev.halt_resume_et}").replace(tzinfo=NY)
            trig_ns = int(trig.timestamp()) * 1_000_000_000
            pre = [t for t in rows if t["ns"] < trig_ns]
            post = [t for t in rows if t["ns"] >= trig_ns]
            first = post[0] if post else None
            first_reg = next((t for t in post if not ({"T", "U"} & set(_conds(t)))), None)
            reopen_print = next((t for t in post if {"5", "O", "Q"} & set(_conds(t))), None)
            item["event"] = {
                "event_id": ev.event_id, "event_type": ev.event_type, "trigger_et": ev.halt_trigger_et,
                "resume_et": ev.halt_resume_et,
                "registry_window_utc": f"[{ev.affected_window_start_utc[11:16]}, {ev.affected_window_end_utc[11:16]})",
                "registry_extension_symbols": list(ev.reopening_auction_extension_symbols),
                "bar_intersects_halt": b0 < res.astimezone(UTC) and b1 > trig.astimezone(UTC),
                "halted_seconds_in_bar": max(0, int((min(b1, res.astimezone(UTC)) - max(b0, trig.astimezone(UTC))).total_seconds())),
                "last_trade_before_trigger": _print_str(pre[-1]) if pre else None,
                "first_trade_at_or_after_trigger": _print_str(first) if first else None,
                "first_regular_trade_after_trigger": _ny(first_reg["ns"]) if first_reg else None,
                "first_reopen_or_open_print": _print_str(reopen_print) if reopen_print else None,
            }
            fr = first_reg["ns"] if first_reg else None
            item["event"]["bar_before_symbol_reopen"] = fr is not None and bn1 <= fr
            item["event"]["bar_in_reopening_window"] = (
                fr is not None and bn0 < fr and bn1 > int(res.timestamp()) * 1_000_000_000)
        out.append(item)
    return out


def long_interval_reconciliation(records: Sequence[Mapping[str, Any]],
                                 intervals: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    tot: Counter = Counter()
    for iid, iv in sorted(intervals.items()):
        if iv["full_window_covered"]:
            continue
        recs = [r for r in records if r["interval_id"] == iid]
        own = iv.get("per_bar") or {}
        c = Counter()
        for r in recs:
            k = "sampled" if r["timestamp_start_utc"] in own else "not_queried"
            c[f"{k}|{r['classification']}"] += 1
            tot[f"{k}|{r['classification']}"] += 1
        rows.append({"interval_id": iid, "symbol": iv["symbol"], "trading_date": iv["trading_date"],
                     "bars": iv["bar_count"],
                     "slices": [{"start_et": datetime.fromisoformat(w["start_utc"]).astimezone(NY).strftime("%H:%M"),
                                 "raw_prints": w["trades_in_window"], "pages": w["pages_fetched"],
                                 "complete": w["pagination_complete"]} for w in iv["windows"]],
                     "rules_status": iv["rules_validation"]["status"], "counts": dict(c)})
    sampled_unres = []
    for r in records:
        iv = intervals[r["interval_id"]]
        if not iv["full_window_covered"] and r["classification"] == "UNRESOLVED":
            sampled_unres.append({"symbol": r["symbol"], "bar_et": r["timestamp_start_ny"][:16],
                                  "per_bar": {k: iv["per_bar"][r["timestamp_start_utc"]].get(k)
                                              for k in ("total_trades", "ohlc_eligible_count", "top_conditions")}})
    return {"intervals": rows, "interval_count": len(rows), "bars": sum(r["bars"] for r in rows),
            "totals": dict(tot), "sampled_unresolved": sampled_unres}


def unresolved_listing(records: Sequence[Mapping[str, Any]], intervals: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in records:
        if r["classification"] != "UNRESOLVED":
            continue
        iv = intervals[r["interval_id"]]
        pb = (iv.get("per_bar") or {}).get(r["timestamp_start_utc"], {})
        out.append({"symbol": r["symbol"], "bar_et": r["timestamp_start_ny"][:16], "interval_id": r["interval_id"],
                    "raw_prints": pb.get("total_trades"), "eligible": pb.get("ohlc_eligible_count"),
                    "rules_status": iv["rules_validation"]["status"],
                    "failing_context": [_ctx_str(d) for d in iv["rules_validation"]["details"] if not d["consistent"]],
                    "failing_context_sessions": sorted({_session(datetime.fromisoformat(d["bar_utc"]))
                                                        for d in iv["rules_validation"]["details"] if not d["consistent"]}),
                    "top_conditions": pb.get("top_conditions")})
    return out


def find_archived_sources(repo_root: Path, names: Iterable[str], search_dirs: Sequence[Path]) -> Dict[str, Any]:
    found: Dict[str, Any] = {}
    for name in names:
        hits = []
        for d in search_dirs:
            if d.is_dir():
                hits.extend(p for p in d.rglob(name) if p.is_file())
        found[name] = [{"path": _rel(p, repo_root), "sha256": _sha_file(p), "bytes": p.stat().st_size} for p in sorted(hits)]
    return found


def pdf_quote_check(pdf_text_path: Optional[Path]) -> Dict[str, Any]:
    if pdf_text_path is None or not pdf_text_path.is_file():
        return {"status": "NOT_RUN", "reason": "no extracted PDF text supplied"}
    text = " ".join(pdf_text_path.read_text(encoding="utf-8", errors="replace").split())
    res = {q: (" ".join(q.split()) in text) for q in MWCB_REPORT_QUOTES}
    return {"status": "PASSED" if all(res.values()) else "FAILED", "quotes": res,
            "text_sha256": _sha_file(pdf_text_path)}


def verify_protected_hashes(repo_root: Path, baseline: Optional[Path]) -> Dict[str, Any]:
    if baseline is None or not baseline.is_file():
        return {"status": "NOT_RUN"}
    ok = bad = missing = 0
    bad_list: List[str] = []
    dirs = Counter()
    listed = set()
    for line in baseline.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        sha, rel = line.split(" ", 1)
        rel = rel.lstrip("*").lstrip("./")
        listed.add(rel)
        dirs[rel.split("/", 1)[0]] += 1
        p = repo_root / rel
        if not p.is_file():
            missing += 1
            bad_list.append(f"MISSING {rel}")
        elif _sha_file(p) != sha:
            bad += 1
            bad_list.append(f"CHANGED {rel}")
        else:
            ok += 1
    extra = []
    for d in dirs:
        for p in (repo_root / d).rglob("*"):
            if p.is_file() and _rel(p, repo_root) not in listed:
                extra.append(_rel(p, repo_root))
    return {"status": "PASSED" if not (bad or missing or extra) else "FAILED", "files": ok + bad + missing,
            "identical": ok, "changed": bad, "missing": missing, "added": len(extra),
            "examples": (bad_list + [f"ADDED {e}" for e in extra])[:20], "by_dir": dict(sorted(dirs.items())),
            "baseline_sha256": _sha_file(baseline)}


# --------------------------------------------------------------------------------------------------- driver
def build_facts(*, repo_root: Path, ev_dir: Path, cohort_symbols: Sequence[str], halt_events: Sequence[Any],
                cohort1_evidence_dir: Optional[Path], pdf_text: Optional[Path], protected_baseline: Optional[Path],
                original_hashes: Optional[Path]) -> Dict[str, Any]:
    rep = ev_dir / "reports"
    summary = json.loads((rep / "gap_classification_summary.json").read_text(encoding="utf-8"))
    records = json.loads((rep / "gap_classification_detailed.json").read_text(encoding="utf-8"))["records"]
    inv_rep = json.loads((rep / "missing_candle_inventory_report.json").read_text(encoding="utf-8"))
    ter = json.loads((rep / "trade_evidence_report.json").read_text(encoding="utf-8"))
    intervals = {i["interval_id"]: i for i in ter["intervals"]}
    md_text = (rep / "phase1_priority4_gap_recovery_report.md").read_text(encoding="utf-8")
    replay = json.loads((rep / "recovery_replay_verification.json").read_text(encoding="utf-8"))
    base_chk = json.loads((rep / "baseline_directories_integrity_check.json").read_text(encoding="utf-8"))
    halts_json = json.loads((ev_dir / "halts" / "official_halt_events.json").read_text(encoding="utf-8"))
    residual = json.loads((rep / "residual_gaps_report.json").read_text(encoding="utf-8"))

    cited = sorted({str(r["evidence_details"].get("archived_evidence_file")) for r in records
                    if r["evidence_details"].get("archived_evidence_file")})
    cited_present_in_ev = {c: (ev_dir / c).is_file() for c in cited}
    search = [d for d in (cohort1_evidence_dir, ev_dir) if d is not None]
    registry_files = {Path(str(e.archived_evidence_file)).name for e in halt_events if e.archived_evidence_file}
    sources = find_archived_sources(repo_root, sorted({Path(c).name for c in cited} | registry_files
                                                      | {"evidence_manifest.json", "sec_34_92428_mwcb_notice.pdf"}),
                                    search)
    c1_manifest = []
    if cohort1_evidence_dir is not None and (cohort1_evidence_dir / "halts/evidence/evidence_manifest.json").is_file():
        c1_manifest = json.loads((cohort1_evidence_dir / "halts/evidence/evidence_manifest.json").read_text(encoding="utf-8"))
    for name, hits in sources.items():
        m = next((x for x in c1_manifest if x.get("file") == name), None)
        for h in hits:
            h["matches_cohort1_manifest_sha256"] = (m is not None and m.get("sha256") == h["sha256"])
            if m is not None:
                h["source_url"] = m.get("resolved_url")

    integrity = verify_all_evidence(ev_dir)
    orig = {"status": "NOT_RUN"}
    if original_hashes is not None and original_hashes.is_file():
        ok = bad = 0
        for line in original_hashes.read_text(encoding="utf-8").splitlines():
            sha, rel = line.split(" ", 1)
            p = ev_dir.parent / rel.lstrip("*")
            if p.is_file() and _sha_file(p) == sha:
                ok += 1
            else:
                bad += 1
        orig = {"status": "PASSED" if bad == 0 else "FAILED", "files": ok + bad, "identical": ok, "changed_or_missing": bad}

    return {
        "audit_version": AUDIT_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
        "evidence_dir": _rel(ev_dir, repo_root), "cohort_symbols": list(cohort_symbols),
        "classification": classification_reconciliation(summary, records, inv_rep, intervals, md_text, cohort_symbols),
        "no_trade": no_trade_reconciliation(ev_dir, records, intervals),
        "rules_failures": rules_failure_analysis(intervals),
        "unresolved": unresolved_listing(records, intervals),
        "edge_candidates": edge_candidate_review(ev_dir, records, intervals, halt_events, EDGE_CANDIDATES),
        "mcd_candidate": edge_candidate_review(ev_dir, records, intervals, halt_events, (MCD_CANDIDATE,)),
        "mwcb_reopen_table": mwcb_reopen_table(ev_dir, records, intervals, halt_events),
        "long_intervals": long_interval_reconciliation(records, intervals),
        "evidence_integrity": integrity,
        "requests": {"trade_pages": integrity["trade_evidence_v2"]["pages"],
                     "trade_windows": sum(len(iv["windows"]) for iv in intervals.values()),
                     "multi_page_windows": sum(1 for iv in intervals.values() for w in iv["windows"] if w["pages_fetched"] > 1),
                     "report_requests_made_sum": sum(int(iv.get("requests_made") or 0) for iv in intervals.values()),
                     "reused_intervals": sum(1 for iv in intervals.values() if iv.get("reused")),
                     "bars_pages": integrity["bars_recovery"]["pages_fetched_sum"],
                     "control_pages": integrity["control"].get("pages_fetched")},
        "evidence_dir_has": {n: (ev_dir / "halts" / "evidence" / n).is_file() for n in sources},
        "packaging": {"cited_archived_files": cited_present_in_ev, "located": sources,
                      "registry_files": sorted(registry_files),
                      "halts_registry_archived_evidence_manifest_entries": len(halts_json.get("archived_evidence_manifest") or []),
                      "pdf_quote_check": pdf_quote_check(pdf_text)},
        "baseline_check_scope": {"dirs": sorted(base_chk["before"].keys()), "method": "file_count + total_bytes per directory",
                                 "all_unchanged": base_chk["all_unchanged"]},
        "replay": {"manifests_checked": replay["total_manifests_replayed"], "all_reproducible": replay["all_reproducible"],
                   "symbols": len({c["symbol"] for c in replay["checks"]}),
                   "check_kind": sorted({c["detail"].split(" ")[0] for c in replay["checks"]})},
        "residual_policy_text": residual.get("downstream_handling_policy"),
        "odd_lot_no_ohlc_intervals_field": len(ter.get("odd_lot_no_ohlc_intervals") or []),
        "original_evidence_hashes": orig,
        "protected_pilot_hashes": verify_protected_hashes(repo_root, protected_baseline),
    }


def _md_table(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> List[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return out


CLASS_ORDER = ("VERIFIED_MARKET_WIDE_HALT", "VERIFIED_SYMBOL_SPECIFIC_HALT", "VERIFIED_NO_TRADE", "PROVIDER_DATA_GAP",
               "UNRESOLVED", "RECOVERED_FROM_ALPACA", "CONFLICTING_SOURCE_DATA", "CALENDAR_MISMATCH",
               "PRE_LISTING_OR_POST_DELISTING")


def render_versioned_report(f: Mapping[str, Any]) -> str:
    """Replacement for the generated Markdown: every statement is derived from this cohort's facts."""
    cl = f["classification"]
    total = cl["detailed_total"]
    counts = {**{k: 0 for k in CLASS_ORDER}, **cl["detailed_counts"]}
    by_sym = cl["by_symbol"]
    kind = cl["evidence_kind"]
    nt = f["no_trade"]["per_symbol"]
    li = f["long_intervals"]

    def syms_with(c: str) -> str:
        return ", ".join(f"{s} {v[c]}" for s, v in sorted(by_sym.items(), key=lambda x: -x[1].get(c, 0)) if v.get(c))

    L = [
        "# Phase 1 Priority 4: Cohort 2 Missing-Candle Classification (versioned report b2_1)",
        "",
        f"Supersedes, without modifying it, `reports/phase1_priority4_gap_recovery_report.md` (that file's narrative "
        f"column was copied from Cohort 1 and names symbols that are not in this cohort). Generated by `{AUDIT_VERSION}` "
        f"from `gap_classification_detailed.json` and the raw trade pages under `{f['evidence_dir']}`.",
        "",
        f"- Missing expected regular-session 5m bars: **{total}** (inventory: {cl['inventory_total']}; "
        f"summary = detailed: {cl['summary_equals_detailed']}).",
        f"- Recovered from Alpaca re-query: **{counts['RECOVERED_FROM_ALPACA']}**; conflicting source data: "
        f"**{counts['CONFLICTING_SOURCE_DATA']}**.",
        "",
        "## Classification summary",
        "",
    ]
    L += _md_table(["Classification", "Bars", "Share", "Symbols (bars)"],
                   [(f"`{c}`", counts[c], f"{counts[c] / total * 100:.2f}%", syms_with(c) or "none")
                    for c in CLASS_ORDER if counts[c] or c in ("VERIFIED_SYMBOL_SPECIFIC_HALT", "RECOVERED_FROM_ALPACA")])
    L += ["", "## What each class means here", "",
          "- `VERIFIED_NO_TRADE`: the bar's own 5-minute window held SIP trade prints, but **none was OHLC-eligible** "
          "under the condition rules (`NON_OHLC_UPDATE_TRADE_CONDITIONS`), and those rules reproduced the provider's "
          "high/low on the present context bars of the same query. It does **not** mean zero raw prints: these "
          f"{counts['VERIFIED_NO_TRADE']} bars hold "
          f"{sum(v['raw_prints'] for v in nt.values())} raw prints between them.",
          "- `PROVIDER_DATA_GAP`: zero bars returned on re-query and zero OHLC-eligible prints in the evidence used, "
          "with no halt matched in the registry. A registry miss is not proof that no halt occurred (see the audit, §3).",
          "- `VERIFIED_MARKET_WIDE_HALT`: bar inside a registry MWCB window, zero OHLC-eligible prints.",
          "- `UNRESOLVED`: evidence insufficient; never promoted to make a gate pass.", "",
          "## Evidence basis per class", ""]
    L += _md_table(["Classification", "Own full-window query", "Own 5-min slice", "Interval-level only (not queried)"],
                   [(f"`{c}`", kind.get(f"{c}|FULL_WINDOW", 0), kind.get(f"{c}|OWN_SLICE", 0),
                     kind.get(f"{c}|INTERVAL_LEVEL_ONLY", 0)) for c in CLASS_ORDER if counts[c]])
    L += ["", f"The {li['totals'].get('not_queried|PROVIDER_DATA_GAP', 0)} interval-level bars belong to "
          f"{li['interval_count']} whole-session intervals ({li['bars']} bars) on which only three 5-minute slices "
          "were queried. They are **not individually trade-verified**.", "",
          "## VERIFIED_NO_TRADE by symbol (recomputed from raw pages)", ""]
    L += _md_table(["Symbol", "Bars", "Raw prints", "With condition I", "Without I", "Size >= 100", "OHLC-eligible"],
                   [(s, v["bars"], v["raw_prints"], v["cond_I"], v["no_cond_I"], v["size_ge_100"], v["eligible"])
                    for s, v in nt.items()])
    L += ["", "## Symbol-level breakdown (all classes)", ""]
    cols = [c for c in CLASS_ORDER if counts[c]]
    L += _md_table(["Symbol"] + [c.replace("VERIFIED_", "V_") for c in cols] + ["Total"],
                   [[s] + [v.get(c, 0) for c in cols] + [sum(v.values())] for s, v in by_sym.items()])
    L += ["", "Integrity, request accounting, MWCB edge cases and open decisions: `B2_1_INDEPENDENT_AUDIT.md`.", ""]
    return "\n".join(L)


def render_audit(f: Mapping[str, Any]) -> str:
    cl, nt, rf, li = f["classification"], f["no_trade"], f["rules_failures"], f["long_intervals"]
    ei, rq, pk = f["evidence_integrity"], f["requests"], f["packaging"]
    tr, br, ctrl = ei["trade_evidence_v2"], ei["bars_recovery"], ei["control"]
    bk = nt["per_symbol"].get("BKNG", {})
    L: List[str] = [
        "# B2.1: Independent audit of the Cohort 2 trade-evidence retrieval",
        "",
        f"Audit version `{AUDIT_VERSION}`, generated {f['generated_at_utc']}. Evidence dir `{f['evidence_dir']}`. "
        "Read-only: no network access, no classification changed, no existing file written. "
        "**Phase 1 remains BLOCKED.**",
        "",
        "## 0. Integrity of what was audited",
        "",
        f"- Trade evidence v2: {tr['archives']} archives; gz SHA-256 OK {tr['gz_sha256_ok']}/{tr['archives']}, payload "
        f"SHA-256 OK {tr['payload_sha256_ok']}/{tr['archives']}, page SHA-256 OK {tr['page_sha256_ok']}/{tr['pages']}; "
        f"incomplete windows {tr['incomplete_windows']}; previous evidence rejected {tr['rejected_previous_evidence']}.",
        f"- Bar re-query archives: {br['archives']}; gz OK {br['gz_sha256_ok']}, payload OK {br['payload_sha256_ok']}; "
        f"pagination incomplete {br['pagination_incomplete']}; bar rows returned {br['returned_rows']} (all context bars, "
        f"0 target bars).",
        f"- Control (PG 2022-01-26): gz OK {ctrl.get('gz_sha256_ok')}, payload OK {ctrl.get('payload_sha256_ok')}.",
        f"- Original evidence files unchanged by this audit: {f['original_evidence_hashes'].get('status')} "
        f"({f['original_evidence_hashes'].get('identical')}/{f['original_evidence_hashes'].get('files')}).",
        f"- Protected pilot datasets (SHA-256 of every file vs the pre-remediation baseline): "
        f"{f['protected_pilot_hashes'].get('status')} ({f['protected_pilot_hashes'].get('identical')}/"
        f"{f['protected_pilot_hashes'].get('files')} identical, {f['protected_pilot_hashes'].get('changed')} changed, "
        f"{f['protected_pilot_hashes'].get('missing')} missing, {f['protected_pilot_hashes'].get('added')} added).",
        "",
        "## 1. Report defects (Task 1)",
        "",
        f"Counts reconcile: summary = detailed ({cl['summary_equals_detailed']}), by-symbol summary = detailed "
        f"({cl['summary_by_symbol_equals_detailed']}), inventory {cl['inventory_total']} = detailed "
        f"{cl['detailed_total']}, inventory by symbol = detailed ({cl['inventory_by_symbol_equals_detailed']}). "
        "The defects are in the Markdown narrative and in fixed text inside the generator:",
        "",
        f"1. `phase1_priority4_gap_recovery_report.md` names symbols that are not in Cohort 2: "
        f"{', '.join(cl['md_foreign_symbols_named']) or 'none'}. The 'Primary Cause' column is hardcoded in "
        "`gap_recovery._write_all_reports` (GOOGL/COST for no-trade, UNH/V/WMT/XOM for provider gaps, WMT for the "
        "symbol halt) and is printed for every cohort.",
        f"2. The Markdown table omits `UNRESOLVED` ({cl['md_rows_missing'].get('UNRESOLVED', 0)} bars), so its rows "
        f"sum to {sum(cl['md_table_rows'].values())}, not {cl['detailed_total']}.",
        "3. The `VERIFIED_NO_TRADE` text ('0 OHLC-eligible round-lot trades; 100% odd-lot I / avg-price W') "
        "overstates what is shown: the class means zero OHLC-eligible prints, not zero raw prints and not that every "
        "print is I or W (§2).",
        "4. The `PROVIDER_DATA_GAP` reason string in `classify_missing_timestamp` says 'with no regulatory halt' "
        "whenever the halt registry has no match. That is a registry miss, not evidence that no halt occurred (§3).",
        "5. `residual_gaps_report.json` policy text for `PROVIDER_DATA_GAP` cites Cohort 1 dates/symbols "
        "('2022-01-26 15:00-16:00 U..X').",
        f"6. `trade_evidence_report.json` field `odd_lot_no_ohlc_intervals` lists {f['odd_lot_no_ohlc_intervals_field']} "
        "intervals: for v2 evidence the interval-level flag includes the context bars (which have eligible prints), "
        "so the field no longer means what its name says. Per-bar summaries are the authority.",
        f"7. Classification records cite `halts/evidence/*.pdf|.html`, but those files are not inside this evidence dir "
        f"and `halts/official_halt_events.json` has {pk['halts_registry_archived_evidence_manifest_entries']} archived "
        "evidence entries (§5).",
        "",
        "A versioned replacement is written next to the original: `phase1_priority4_gap_recovery_report.b2_1.md`. "
        "The original is left as generated. The generator itself is not changed in this step (a fix needs approval).",
        "",
        "## 2. VERIFIED_NO_TRADE and the odd-lot evidence (Task 2)",
        "",
    ]
    L += _md_table(["Symbol", "Bars", "Raw prints", "Cond. I", "No I", "Size>=100", "I and size>=100",
                    "No I and size<100", "OHLC-eligible", "Bars with 0 raw prints"],
                   [(s, v["bars"], v["raw_prints"], v["cond_I"], v["no_cond_I"], v["size_ge_100"],
                     v["I_and_size_ge_100"], v["noI_and_size_lt_100"], v["eligible"], v["bars_zero_raw_prints"])
                    for s, v in nt["per_symbol"].items()])
    L += ["", f"Report per-bar summaries that disagree with the raw recomputation: "
          f"{nt['bars_where_report_summary_disagrees_with_raw']}.", "",
          f"**BKNG check of the stated totals:** bars {bk.get('bars')} (stated 9,112), raw prints {bk.get('raw_prints')} "
          f"(stated 1,196,021), condition I {bk.get('cond_I')} (stated 1,195,354), without I {bk.get('no_cond_I')} "
          f"(stated 667), size>=100 {bk.get('size_ge_100')} (stated 667), OHLC-eligible {bk.get('eligible')} (stated 0).",
          "",
          f"The size>=100 prints and the prints without `I` are the same set for BKNG "
          f"(I-and-size>=100 = {bk.get('I_and_size_ge_100')}, no-I-and-size<100 = {bk.get('noI_and_size_lt_100')}). "
          "Condition sets of the BKNG prints without `I`:", ""]
    L += _md_table(["Condition set", "Prints"], list(nt["non_I_condition_sets"].get("BKNG", {}).items())[:15])
    L += ["", "Excluding codes on those prints (a print can carry several): "
          + ", ".join(f"`{k}` {v}" for k, v in nt["non_I_excluding_codes"].get("BKNG", {}).items()) + ".", "",
          "**Relation between the histogram and the rule.** A print is OHLC-eligible only if none of its condition "
          "codes is in `NON_OHLC_UPDATE_TRADE_CONDITIONS` = {I, W, Z, 4, Q, C, G, H, M, N, P, R, T, U, V, 7, 9}. The "
          "histogram is descriptive; eligibility is a per-print test against that set. `I` (odd lot) is one member "
          "of the set, not the rule. Every BKNG round-lot print in these bars carries some other excluding code, so "
          "the bar has no eligible print even though round lots traded.", "",
          "**Rule validation:** a no-trade class is issued only when the same query's present context bars are "
          "reproduced (high/low = max/min of eligible prints). Rules status of the intervals holding these bars: "
          + "; ".join(f"{s}: " + ", ".join(f"{k} {v}" for k, v in c.items()) for s, c in nt["rules_validation_of_intervals"].items())
          + ".", "",
          "**Wording:** the odd-lot explanation is *strongly supported by evidence* (raw pages, hashed, recomputed "
          "here): almost all prints in these bars are odd lots, and the remaining round lots all carry excluding "
          "codes. It is not a classification rule: the classifier tests eligibility, and nothing in it refers to odd "
          "lots. The listed causes are the provider's own condition codes, not a fact about the market beyond them.",
          "", "## 3. MWCB event-edge provider gaps (Task 3)", "",
          "Official times (archived MWCB Working Group report, text check "
          f"{pk['pdf_quote_check'].get('status')}): 2020-03-09 trigger 09:34:13, reopening auctions began 09:49:13; "
          "03-12 trigger 09:35:44, reopen 09:50:44; 03-16 trigger 09:30:01 (most SPX stocks had not completed an "
          "opening auction), reopen 09:45:01; 03-18 trigger 12:56:17, reopen 13:11:17. The report also states that "
          "all SPX stocks reopened within 15 minutes of the end of each halt, so a symbol's own reopening can fall "
          "after the registry window.", "",
          "Registry windows (`DEFAULT_OFFICIAL_HALT_EVENTS`) cover only bars wholly inside the halt; the 09:50 "
          "extension lists only Cohort 1 symbols (JPM/PG/XOM on 03-09, PG on 03-12), and the 03-16 window starts at "
          "09:35, although the halt began at 09:30:01. That is why these bars fell through to `PROVIDER_DATA_GAP`, "
          "whose reason text then asserts 'no regulatory halt'.", "",
          "Summary of the ten candidates (detail per bar below):", ""]
    L += _md_table(["Symbol", "Date", "Bar ET", "Halted s in bar", "Raw prints", "Symbol's first re-open/open print",
                    "Rules", "Current", "Recommendation"],
                   [(c["symbol"], c["trading_date"], c["bar_et"], (c["event"] or {}).get("halted_seconds_in_bar"),
                     c["raw_prints_in_bar"], ((c["event"] or {}).get("first_reopen_or_open_print") or "").split(" x=")[0],
                     c["rules_status"], f"`{c['classification']}`",
                     "halt candidate (not promoted)" if _is_halt_candidate(c) else "keep")
                    for c in f["edge_candidates"] if c.get("found")])
    mt = f["mwcb_reopen_table"]
    aligned = sum(1 for r in mt if r["post_window_alignment"])
    pre_trig = [f"{r['symbol']} {r['date']} {','.join(r['missing_before_trigger'])}" for r in mt if r["missing_before_trigger"]]
    L += ["", "**Corroboration across the cohort.** For every symbol with an interval on an MWCB date: its own first "
          "re-open/open print after the trigger (from its own archived window) and the bars it is missing. Check: "
          "after the registry window, a bar is missing exactly when it ends at or before that symbol's re-open "
          f"print. It holds for **{aligned}/{len(mt)}** symbol-dates. Bars missing at or before the trigger "
          f"(not covered by this check): {'; '.join(pre_trig) or 'none'}.", ""]
    L += _md_table(["Date", "Symbol", "First re-open/open print", "Missing bars (class)", "Aligned",
                    "Raw prints in halt-class bars"],
                   [(r["date"], r["symbol"], (r["first_reopen_print"] or "none in window").split(" x=")[0]
                     + ("" if not r["first_reopen_print"] else " (" + r["first_reopen_print"].split(" c=")[-1] + ")"),
                     "; ".join(r["missing_bars"]), r["post_window_alignment"], r["raw_prints_in_halt_bars"]) for r in mt])
    if pre_trig:
        L += ["", "The bars at or before a trigger listed above include the halt-straddling opening bar (e.g. a trigger "
              "one second after the open). Those classed `UNRESOLVED` (§8) carry a few ineligible prints and are not "
              "promoted; they belong to the same registry decision as the candidates.", ""]
    else:
        L.append("")
    for c in f["edge_candidates"]:
        if not c.get("found"):
            L += [f"- {c['symbol']} {c['bar_et']}: not found in the detailed classification.", ""]
            continue
        ev = c["event"] or {}
        L += [f"### {c['symbol']} {c['trading_date']} {c['bar_et']} ({c['exchange']})", ""]
        L += _md_table(["Item", "Value"], [
            ("Interval / bar (UTC)", f"`{c['interval_id']}` {c['bar_utc']}"),
            ("Event", f"{ev.get('event_id')}: trigger {ev.get('trigger_et')} ET, reopening auctions {ev.get('resume_et')} ET"),
            ("Registry window / extension", f"{ev.get('registry_window_utc')} UTC; extension symbols "
                                             f"{ev.get('registry_extension_symbols') or 'none'}; registry match: {c['registry_match']}"),
            ("Intersects halt", f"{ev.get('bar_intersects_halt')} ({ev.get('halted_seconds_in_bar')} s of the bar inside "
                                "[trigger, reopen))"),
            ("In symbol's reopening window", f"{ev.get('bar_in_reopening_window')} (bar ends before the symbol's first "
                                             f"regular print: {ev.get('bar_before_symbol_reopen')})"),
            ("Last print before trigger", ev.get("last_trade_before_trigger")),
            ("First print at/after trigger", ev.get("first_trade_at_or_after_trigger")),
            ("First re-open/open print", ev.get("first_reopen_or_open_print")),
            ("Prints around the bar", f"last before: {c['last_print_before_bar']}; first from bar start: "
                                      f"{c['first_print_from_bar_start']}"),
            ("Trade evidence", f"{c['window_kind']}, pagination complete {c['pagination_complete']}, "
                               f"raw prints in bar {c['raw_prints_in_bar']}"),
            ("Eligibility validation", f"{c['rules_status']}"
                                       + (f"; failing context: {'; '.join(c['rules_failing_context'])}" if c['rules_failing_context'] else "")),
            ("Cohort 2 symbols missing this bar", ", ".join(c["cohort_symbols_missing_same_bar"])),
            ("Current classification", f"`{c['classification']}`"),
            ("Recommended disposition", _edge_disposition(c)),
        ])
        L.append("")
    m = (f["mcd_candidate"] or [{}])[0]
    L += ["### MCD 2023-01-24 09:35 ET", ""]
    if m.get("found"):
        L += _md_table(["Item", "Value"], [
            ("Interval / bar", f"`{m['interval_id']}` {m['bar_et']} / {m['bar_utc']}"),
            ("Registry", "No registry event for MCD (the 2023-01-24 entry names WMT only); registry match: "
                         f"{m['registry_match']}"),
            ("Trade evidence", f"{m['window_kind']}, raw prints in bar {m['raw_prints_in_bar']}, rules {m['rules_status']}"),
            ("Last print before the bar", m["last_print_before_bar"]),
            ("First print from bar start", m["first_print_from_bar_start"]),
            ("Context bars (provider)", "; ".join(m["context_bars"])),
            ("Current classification", f"`{m['classification']}`"),
            ("Recommended disposition", "Do NOT promote. The archived SEC order 34-104934 says 84 NYSE securities "
                                        "entered LULD pauses on 2023-01-24 but does not name them (MCD, and also WMT, "
                                        "do not appear in the archived text). The SIP sequence is consistent with an LULD "
                                        "pause. Recommend relabelling from `PROVIDER_DATA_GAP` to `UNRESOLVED` (suspected "
                                        "symbol pause, unverified) until an authoritative per-symbol halt record is archived."),
        ])
    L += ["", "**Eligibility validation failures overall:** "
          f"{rf['failed_intervals']} intervals FAILED; {rf['failed_only_on_extended_hours_context']} of them fail only "
          "on extended-hours context bars (pre-market prints carry `T`, which the rule set excludes, while the "
          f"provider builds its pre-market bars from them); {rf['failed_on_regular_session_context']} fail on a "
          f"regular-session context bar. Inconsistent context bars by session: {rf['inconsistent_context_bars_by_session']}; "
          f"regular-session reasons: {rf['regular_session_failure_reasons'] or 'none'}. Status counts: {rf['status_counts']}.",
          "", "Intervals failing on a regular-session context bar:", ""]
    L += _md_table(["Interval", "Inconsistent context bars"],
                   [(f"`{x['interval_id']}`", "<br>".join(s for s in x["summary"] if " REGULAR " in f" {s} " or s.startswith("REGULAR")))
                    for x in rf["intervals"] if "REGULAR" in x["sessions_of_failures"]])
    L += ["", "## 4. Whole-session provider gaps (Task 4)", "",
          f"{li['interval_count']} intervals, {li['bars']} bars. Per interval only three 5-minute slices (first, "
          "middle, last bar) were queried. Totals: "
          + ", ".join(f"{k} {v}" for k, v in sorted(li["totals"].items())) + ".", ""]
    L += _md_table(["Interval", "Bars", "Slices (start ET: prints/pages)", "Rules", "Classes"],
                   [(f"`{r['interval_id']}`", r["bars"], "; ".join(f"{s['start_et']}: {s['raw_prints']}/{s['pages']}" for s in r["slices"]),
                     r["rules_status"], ", ".join(f"{k} {v}" for k, v in sorted(r["counts"].items()))) for r in li["intervals"]])
    L += ["", "Sampled UNRESOLVED bars: "
          + "; ".join(f"{u['symbol']} {u['bar_et']} ({u['per_bar']['total_trades']} prints, "
                      f"{u['per_bar']['ohlc_eligible_count']} eligible, conditions "
                      f"{[c['conditions'] for c in (u['per_bar']['top_conditions'] or [])]})" for u in li["sampled_unresolved"]) + ".",
          "", f"**Distinction.** Only {li['totals'].get('sampled|PROVIDER_DATA_GAP', 0)} of these provider-gap bars have "
          "their own (slice) evidence, and none has context bars, so no eligibility validation exists for any of them. "
          f"The other {li['totals'].get('not_queried|PROVIDER_DATA_GAP', 0)} bars inherit the interval's three-slice "
          "result. They must be reported as `PROVIDER_DATA_GAP (interval-inferred)` and are **not individually "
          "trade-verified**. Closing this needs full-session trade queries for the 19 intervals (separate approval; "
          "if the provider holds no prints for those sessions each query is one page, otherwise more).", "",
          "## 5. Evidence packaging (Task 5)", ""]
    rows = []
    for name, hits in pk["located"].items():
        if hits:
            for h in hits:
                rows.append((name, f"`{h['path']}`", h["sha256"],
                             "n/a (the manifest)" if name == "evidence_manifest.json" else h.get("matches_cohort1_manifest_sha256"),
                             h.get("source_url") or ""))
        else:
            rows.append((name, "NOT FOUND locally", "", "", ""))
    L += _md_table(["File", "Local path", "SHA-256", "Matches Cohort 1 manifest", "Source URL"], rows)
    L += ["", f"Cited paths present inside this evidence dir: {pk['cited_archived_files']}. The files exist only in the "
          "Cohort 1 evidence dir; they are linked by hash in `B2_1_evidence_dependency_manifest.json` (no copy, no "
          "download).", "",
          "**Scope of the run's own baseline check** (`baseline_directories_integrity_check.json`): "
          f"{f['baseline_check_scope']['method']} for {', '.join(f['baseline_check_scope']['dirs'])}; result "
          f"all_unchanged={f['baseline_check_scope']['all_unchanged']}. It does not hash content (a same-size edit is "
          "invisible to it) and does not cover `pilot_sip_desktop_v1` or `pilot_sip_gap_recovery_v1`. The SHA-256 check "
          "in §0 covers all six `pilot_sip_*` directories.", "",
          "## 6. Request accounting (Task 6)", ""]
    L += _md_table(["Item", "Count", "Source"], [
        ("Trade evidence windows", rq["trade_windows"], "trade_evidence_report windows"),
        ("Trade evidence HTTP pages (= requests)", rq["trade_pages"], "archived pages; = sum of meta requests_made "
                                                                      f"({tr['requests_made_sum']})"),
        ("Extra pages from multi-page windows", rq["trade_pages"] - rq["trade_windows"], f"{rq['multi_page_windows']} windows"),
        ("/v2/stocks/bars responses", rq["bars_pages"], f"{br['archives']} bar archives"),
        ("PG control /v2/stocks/trades", rq["control_pages"], f"meta written {ctrl.get('meta_mtime_utc')}"),
        ("Confirmed total", rq["trade_pages"] + rq["bars_pages"] + int(rq["control_pages"] or 0), "archived responses"),
    ])
    L += ["", f"Reused intervals in this run: {rq['reused_intervals']} (single pass, nothing resumed). Ambiguities: "
          "(a) the control query is not counted in `trade_requests_made_this_run` (it uses the legacy fetch path); "
          f"(b) it has no request id, page hash or retrieval time in its meta (request id {ctrl.get('has_request_id')}, "
          f"retrieved_at {ctrl.get('has_retrieved_at')}), and its window end is sent inclusive; its file time places it "
          "after the last interval of this run; (c) HTTP retries inside the client (for example on 429) are not "
          "archived, so the count is of archived responses, not of attempts.", "",
          "## 7. Replay and phase discipline (Task 7)", "",
          f"`recovery_replay_verification.json` checked {f['replay']['manifests_checked']} Cohort 2 canonical 5m "
          f"manifests (all reproducible: {f['replay']['all_reproducible']}; check kind {f['replay']['check_kind']}): "
          "the manifests with missing bars, by manifest file hashes, row count and content digest. It is **not** the "
          "raw-to-canonical replay, it covers no 15m/1h layer, and it is not the required 280-chunk replay (Stage D). "
          "Full replay is not complete.", "",
          "Cohort 2 corporate actions and point-in-time processing have **not started**: "
          "`corporate_actions_lineage_report.json` reports the CA dir unmodified and no Cohort 2 symbol appears in "
          "`pilot_sip_corporate_actions_v1`.", "",
          "## 8. Unresolved bars", ""]
    L += _md_table(["Symbol", "Bar ET", "Prints", "Eligible", "Rules", "Failing context bars", "Bar's conditions"],
                   [(u["symbol"], u["bar_et"], u["raw_prints"], u["eligible"], u["rules_status"],
                     "<br>".join(u["failing_context"]) or "-",
                     ", ".join(f"{c['conditions']}×{c['count']}" for c in (u["top_conditions"] or [])[:4]))
                    for u in f["unresolved"]])
    grp: Dict[str, List[str]] = defaultdict(list)
    for u in f["unresolved"]:
        k = ("regular-session context failed (rules do not reproduce the provider there; correctly UNRESOLVED)"
             if "REGULAR" in u["failing_context_sessions"] else
             "only extended-hours context failed (would be re-examined by decision 3 below)"
             if u["failing_context_sessions"] else "no context bars (slice evidence)")
        grp[k].append(f"{u['symbol']} {u['bar_et']}")
    L += [""] + [f"- {k}: {', '.join(v)}" for k, v in sorted(grp.items())] + [""]
    L += ["", "## 9. Decisions needed and remaining blockers", "",
          "1. MWCB edge bars (§3): approve or reject a registry change (symbol-level reopening extension from SIP "
          "re-opening prints, and a 03-16 window from 09:30 for symbols that had not opened). Nothing is promoted now.",
          "2. MCD 2023-01-24 09:35: relabel to `UNRESOLVED` pending an authoritative per-symbol pause record.",
          "3. Rule validation: restrict context bars to the regular session (or model `T` for extended-hours bars) "
          "before re-running the analysis offline; this changes no evidence and needs no network.",
          "4. 19 whole-session intervals: approve full-session trade queries, or keep them labelled interval-inferred.",
          "5. Generator fixes (§1): cohort-neutral narrative, UNRESOLVED row, reason text, policy text.",
          "6. Remaining Phase 1 blockers: Cohort 1 regeneration, Cohort 2 corporate actions and PIT, 280-chunk replay "
          "(Stage D), DCG re-verification. **Phase 1 remains BLOCKED.**", ""]
    return "\n".join(L)


def _is_halt_candidate(c: Mapping[str, Any]) -> bool:
    ev = c.get("event") or {}
    return bool(c["raw_prints_in_bar"] == 0 and (ev.get("bar_intersects_halt") or ev.get("bar_in_reopening_window"))
                and ev.get("bar_before_symbol_reopen"))


def _edge_disposition(c: Mapping[str, Any]) -> str:
    if _is_halt_candidate(c):
        return ("Candidate for `VERIFIED_MARKET_WIDE_HALT` via a symbol-level reopening extension: zero prints, bar "
                "overlaps the halt or the symbol's pending reopening, and the next print is the symbol's re-open/open "
                "print. NOT promoted; needs approval of the registry change. Until then the `PROVIDER_DATA_GAP` reason "
                "text ('no regulatory halt') is unsupported.")
    return "Keep current classification; no halt overlap shown by the evidence."


def build_dependency_manifest(f: Mapping[str, Any]) -> Dict[str, Any]:
    pk = f["packaging"]
    authority = {
        "mwcb_working_group_report_2021.pdf": "Report of the Market-Wide Circuit Breaker Working Group (NYSE-hosted); "
                                              "official MWCB trigger and reopening times, 2020-03-09/12/16/18",
        "sec_34_92428_mwcb_notice.pdf": "SEC Release No. 34-92428 (MWCB rule filing notice)",
        "sec_34_104934_nyse_opening_auctions.pdf": "SEC Release No. 34-104934 (NYSE 2023-01-24 opening-auction "
                                                   "incident; names no individual security)",
        "alpaca_sip_trade_conditions_faq.html": "Alpaca market-data FAQ (trade conditions in bar construction)",
    }
    deps = []
    for name, hits in pk["located"].items():
        if name == "evidence_manifest.json":
            continue
        refs = []
        if f"halts/evidence/{name}" in pk["cited_archived_files"]:
            refs.append("classification records: evidence_details.archived_evidence_file")
        if name in pk["registry_files"]:
            refs.append("halt registry: archived_evidence_file")
        if name == "sec_34_92428_mwcb_notice.pdf":
            refs.append("halt registry: document_ref (SEC Release No. 34-92428), not as a file path")
        deps.append({"file": name, "authority": authority.get(name), "referenced_by": refs,
                     "present_in_evidence_dir": (f["evidence_dir_has"].get(name, False)),
                     "status": "ARCHIVED_ELSEWHERE_LINKED_BY_HASH" if hits else "MISSING_ARCHIVE_DEPENDENCY",
                     "locations": hits})
    return {"audit_version": AUDIT_VERSION, "evidence_dir": f["evidence_dir"], "dependencies": deps,
            "pdf_quote_check": pk["pdf_quote_check"]}


def write_outputs(f: Mapping[str, Any], out_dir: Path) -> Dict[str, str]:
    paths = {k: out_dir / v for k, v in OUT_NAMES.items()}
    for p in paths.values():
        refuse_output(p)
    out_dir.mkdir(parents=True, exist_ok=True)
    texts = {"facts": json.dumps(f, indent=2, sort_keys=True, default=str) + "\n",
             "deps": json.dumps(build_dependency_manifest(f), indent=2, sort_keys=True) + "\n",
             "report_v2": render_versioned_report(f), "audit": render_audit(f)}
    written = {}
    for k, p in paths.items():
        p.write_text(texts[k], encoding="utf-8")
        written[k] = hashlib.sha256(p.read_bytes()).hexdigest()
    return written


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.1 independent read-only audit of a gap-recovery evidence dir")
    ap.add_argument("--evidence-dir", required=True)
    ap.add_argument("--cohort", default="cohort2")
    ap.add_argument("--cohort1-evidence-dir", default="pilot_sip_gap_recovery_v1")
    ap.add_argument("--pdf-text", default=None, help="text extracted from the archived MWCB report (pdftotext)")
    ap.add_argument("--protected-baseline", default=None, help="sha256sum file of the protected pilot datasets")
    ap.add_argument("--original-hashes", default=None, help="sha256sum file of the evidence dir taken before the audit")
    ap.add_argument("--output-dir", default=None, help="default: <evidence-dir>/reports")
    a = ap.parse_args(argv)
    from .gap_recovery import DEFAULT_OFFICIAL_HALT_EVENTS
    from .pilot_sip import PILOT_COHORTS

    repo = Path.cwd()
    ev = Path(a.evidence_dir)
    facts = build_facts(repo_root=repo, ev_dir=ev, cohort_symbols=list(PILOT_COHORTS[a.cohort].symbols),
                        halt_events=DEFAULT_OFFICIAL_HALT_EVENTS,
                        cohort1_evidence_dir=Path(a.cohort1_evidence_dir) if a.cohort1_evidence_dir else None,
                        pdf_text=Path(a.pdf_text) if a.pdf_text else None,
                        protected_baseline=Path(a.protected_baseline) if a.protected_baseline else None,
                        original_hashes=Path(a.original_hashes) if a.original_hashes else None)
    written = write_outputs(facts, Path(a.output_dir) if a.output_dir else ev / "reports")
    for k, sha in written.items():
        print(f"{OUT_NAMES[k]}  sha256={sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
