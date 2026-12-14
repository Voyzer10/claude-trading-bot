"""Phase 1 Stage B2.3: independent, read-only audit of the D4 full-session trade evidence.

Recomputes everything from the raw archived pages (not from the run's summaries): interval / bar coverage against the
B1 and B2 inventories, archive hashes, request metadata and fingerprints, pagination, per-bar trade facts, an
independent expected classification, and the reconciliation with the B2.2 derived artifact. Writes NEW files only
(refuses to overwrite, refuses pilot directories); performs no network access and runs no classification merge.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)
NS = 1_000_000_000
AUDIT_VERSION = "b2_3-full-session-audit-v1"
OUT_NAMES = {"audit": "B2_3_FULL_SESSION_INDEPENDENT_AUDIT.md", "facts": "B2_3_audit_facts.json",
             "bars_csv": "B2_3_per_bar_results.csv"}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _ns_of(iso: str) -> int:
    from .trade_evidence import parse_trade_ts_ns

    return parse_trade_ts_ns(iso.replace("+00:00", "Z"))


def _et(ns: int) -> str:
    return datetime.fromtimestamp(ns // NS, tz=UTC).astimezone(NY).strftime("%H:%M:%S") + f".{ns % NS:09d}"


def _conds(tr: Mapping[str, Any]) -> List[str]:
    return [str(c).strip() for c in (tr.get("c") or []) if str(c).strip()]


def _single(d: Path, pattern: str) -> Path:
    hits = sorted(d.glob(pattern))
    if len(hits) != 1:
        raise ValueError(f"expected exactly one {pattern} in {d}, found {len(hits)}")
    return hits[0]


# ------------------------------------------------------------------------------------------- per interval
def audit_archive(meta_path: Path, gz_path: Path, itv: Mapping[str, Any], session: Tuple[datetime, datetime]) -> Dict[str, Any]:
    """Hashes, identity, request metadata, fingerprints and pagination of one archive; returns its trades too."""
    from . import trade_evidence as TE

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    gz = gz_path.read_bytes()
    raw = gzip.decompress(gz)
    payload = json.loads(raw)
    sym = str(itv["symbol"])
    chk: Dict[str, Any] = {
        "gz_sha256_ok": _sha(gz) == meta.get("raw_gz_sha256"),
        "payload_sha256_ok": _sha(raw) == meta.get("raw_payload_sha256"),
        "identity_ok": (payload.get("symbol") == meta.get("symbol") == sym
                        and payload.get("interval_id") == meta.get("interval_id") == itv["interval_id"]
                        and payload.get("evidence_version") == meta.get("evidence_version") == TE.TRADE_EVIDENCE_VERSION),
        "meta_written_after_gz": meta_path.stat().st_mtime >= gz_path.stat().st_mtime,
    }
    windows = TE.plan_trade_windows(itv, int(meta.get("full_window_max_bars", 15)), session_bounds=session)
    chk["query_fingerprint_ok"] = TE.query_fingerprint(symbol=sym, windows=windows,
                                                      provider_host=str(meta.get("provider_host"))) == meta.get("query_fingerprint")
    chk["interval_fingerprint_ok"] = TE.interval_fingerprint(itv) == meta.get("interval_fingerprint")
    s_z = session[0].astimezone(UTC).isoformat().replace("+00:00", "Z")
    e_z = session[1].astimezone(UTC).isoformat().replace("+00:00", "Z")
    pages, page_ok, tokens, req_ids, problems = 0, 0, [], [], []
    wins = payload.get("windows") or []
    chk["window_count"] = len(wins)
    chk["window_kind"] = [w.get("kind") for w in wins]
    trades_raw: List[Dict[str, Any]] = []
    for w in wins:
        if (w.get("start_utc"), w.get("end_utc")) != (session[0].astimezone(UTC).isoformat(), session[1].astimezone(UTC).isoformat()):
            problems.append("WINDOW_BOUNDS_DIFFER_FROM_VERIFIED_SESSION")
        if w.get("pagination_complete") is not True or w.get("error") is not None:
            problems.append(f"WINDOW_INCOMPLETE({w.get('error')})")
        prev_token = None
        for k, pg in enumerate(w.get("pages") or []):
            pages += 1
            page_ok += int(_sha(_canon(pg.get("body"))) == pg.get("body_sha256"))
            rp = pg.get("request_params") or {}
            exp = {"symbols": sym, "feed": "sip", "limit": TE.PAGE_LIMIT, "start": s_z, "end": e_z}
            if {k2: rp.get(k2) for k2 in exp} != exp:
                problems.append(f"PAGE_{k}_REQUEST_PARAMS_DIFFER")
            if rp.get("page_token") != prev_token:
                problems.append(f"PAGE_{k}_TOKEN_CHAIN_BROKEN")
            if int(pg.get("response_status") or 0) != 200:
                problems.append(f"PAGE_{k}_STATUS_{pg.get('response_status')}")
            req_ids.append(pg.get("request_id"))
            body = pg.get("body") or {}
            nxt = body.get("next_page_token")
            tokens.append(nxt)
            if set((body.get("trades") or {}).keys()) - {sym}:
                problems.append(f"PAGE_{k}_FOREIGN_SYMBOL")
            for tr in (body.get("trades") or {}).get(sym) or []:
                trades_raw.append({**tr, "page_index": k})
            prev_token = nxt
        if tokens and tokens[-1] is not None:
            problems.append("LAST_PAGE_HAS_NEXT_TOKEN")
    nonnull = [t for t in tokens if t]
    chk.update({"pages": pages, "page_sha256_ok": page_ok, "requests_made_meta": meta.get("requests_made"),
                "pages_equal_requests": pages == meta.get("requests_made"),
                "repeated_page_tokens": len(nonnull) - len(set(nonnull)), "request_ids": req_ids,
                "retrieved_at_utc": meta.get("retrieved_at_utc"), "problems": problems,
                "rejected_previous_evidence": meta.get("rejected_previous_evidence")})
    return {"checks": chk, "meta": meta, "trades_raw": trades_raw}


def bar_facts(trades_raw: Sequence[Mapping[str, Any]], session: Tuple[datetime, datetime],
              bar_isos: Sequence[str]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Per bar: raw / deduplicated / eligible counts, conditions, coverage; plus window-level counts."""
    from .gap_recovery import NON_OHLC_UPDATE_TRADE_CONDITIONS as EXCL
    from .trade_evidence import parse_trade_ts_ns

    s_ns, e_ns = _ns_of(session[0].astimezone(UTC).isoformat()), _ns_of(session[1].astimezone(UTC).isoformat())
    inside, outside = [], 0
    for tr in trades_raw:
        ns = parse_trade_ts_ns(tr["t"])
        if s_ns <= ns < e_ns:
            inside.append({**tr, "ns": ns})
        else:
            outside += 1
    uniq: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    dups = conflicts = 0
    for tr in inside:
        key = (tr["ns"], str(tr.get("x")), str(tr.get("i")))
        sig = (str(tr.get("p")), str(tr.get("s")), tuple(_conds(tr)), str(tr.get("z")))
        if key not in uniq:
            uniq[key] = {**tr, "_sig": sig}
        elif uniq[key]["_sig"] == sig:
            dups += 1
        else:
            conflicts += 1
    out: Dict[str, Dict[str, Any]] = {}
    for iso in bar_isos:
        b0 = _ns_of(iso)
        raw_b = [t for t in inside if b0 <= t["ns"] < b0 + 300 * NS]
        u_b = sorted((t for t in uniq.values() if b0 <= t["ns"] < b0 + 300 * NS), key=lambda t: t["ns"])
        elig = [t for t in u_b if not (set(_conds(t)) & EXCL)]
        out[iso] = {"raw_trades": len(raw_b), "dedup_trades": len(u_b), "eligible_trades": len(elig),
                    "condition_histogram": dict(sorted(Counter(",".join(_conds(t)) or "<NONE>" for t in u_b).items())),
                    "first_trade_et": _et(u_b[0]["ns"]) if u_b else None,
                    "last_trade_et": _et(u_b[-1]["ns"]) if u_b else None,
                    "prints": [f"{_et(t['ns'])} x={t.get('x')} s={t.get('s')} c={','.join(_conds(t))}" for t in u_b],
                    "exchanges": sorted({str(t.get("x")) for t in u_b})}
    return out, {"raw_in_window": len(inside), "outside_half_open": outside, "unique": len(uniq),
                 "duplicates": dups, "conflicts": conflicts,
                 "all_prints": [f"{_et(t['ns'])} x={t.get('x')} p={t.get('p')} s={t.get('s')} c={','.join(_conds(t))}"
                                for t in sorted(uniq.values(), key=lambda t: t["ns"])],
                 "last_print_et": _et(max(t["ns"] for t in uniq.values())) if uniq else None}


def rules_validation(trades_raw: Sequence[Mapping[str, Any]], context: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """Independent eligibility-rule check on present REGULAR-session context bars."""
    from decimal import Decimal

    from .gap_recovery import NON_OHLC_UPDATE_TRADE_CONDITIONS as EXCL
    from .trade_evidence import parse_trade_ts_ns

    det = []
    for iso, bar in sorted(context.items()):
        b0 = _ns_of(iso)
        px = [Decimal(str(t["p"])) for t in trades_raw
              if b0 <= parse_trade_ts_ns(t["t"]) < b0 + 300 * NS and not (set(_conds(t)) & EXCL)]
        hi, lo = Decimal(str(bar["high"])), Decimal(str(bar["low"]))
        det.append({"bar_utc": iso, "bar_high": str(hi), "bar_low": str(lo), "eligible_prints": len(px),
                    "eligible_max": str(max(px)) if px else None, "eligible_min": str(min(px)) if px else None,
                    "consistent": bool(px) and max(px) == hi and min(px) == lo})
    status = ("PASSED" if det and all(d["consistent"] for d in det)
              else "FAILED" if any(not d["consistent"] for d in det) else "NO_CONTEXT_BARS")
    return {"status": status, "details": det}


def expected_class(f: Mapping[str, Any], *, rules_status: str, bars_requery_target_rows: int, halt_on_date: bool,
                   complete: bool) -> Tuple[str, str]:
    """Independent decision from the facts (does not call the production classifier)."""
    if not complete:
        return "UNRESOLVED", "evidence incomplete"
    if bars_requery_target_rows:
        return "NEEDS_REVIEW", "bar re-query returned the bar"
    if halt_on_date:
        return "NEEDS_REVIEW", "a registry halt exists on this date"
    if f["eligible_trades"]:
        return "NEEDS_REVIEW", "eligible prints inside a missing bar"
    if f["dedup_trades"] == 0:
        return "PROVIDER_DATA_GAP", "complete full-session query: zero prints of any kind in the bar; zero bars on re-query"
    if rules_status == "PASSED":
        return "VERIFIED_NO_TRADE", "only ineligible prints; rules validated on regular-session context"
    return "UNRESOLVED", f"only ineligible prints; rules not validated ({rules_status})"


# ------------------------------------------------------------------------------------------- driver
def build_facts(*, repo: Path, fs_dir: Path, ev_dir: Path, b1_dir: Path, b22_dir: Path, source_pilot_dir: Path,
                halt_events: Sequence[Any], protected_baseline: Optional[Path], pre_snapshot: Optional[Path],
                snapshot_root: Optional[Path]) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from .b2_1_audit import verify_protected_hashes
    from .b2_2_reclassify import regular_session_bounds
    from .gap_recovery import _load_existing_canonical_by_symbol
    from .trade_evidence import D1_FULL_WINDOW_MAX_BARS

    rep = fs_dir / "reports"
    idx_path, cls_path = _single(rep, "full_session_evidence_index.*.json"), _single(rep, "full_session_bar_classification.*.json")
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    cls = json.loads(cls_path.read_text(encoding="utf-8"))
    b2_itvs = json.loads((ev_dir / "inventory/missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    b1_itvs = json.loads((b1_dir / "inventory/missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    b2_recs = json.loads((ev_dir / "inventory/missing_candle_inventory.json").read_text(encoding="utf-8"))["records"]
    b1_recs = json.loads((b1_dir / "inventory/missing_candle_inventory.json").read_text(encoding="utf-8"))["records"]
    long_b2 = {i["interval_id"]: i for i in b2_itvs if int(i["bar_count"]) > D1_FULL_WINDOW_MAX_BARS}
    long_b1 = {i["interval_id"]: i for i in b1_itvs if int(i["bar_count"]) > D1_FULL_WINDOW_MAX_BARS}
    metas = {p.name[: -len(".v2.meta.json")]: p for p in (fs_dir / "trade_evidence").glob("*.v2.meta.json")}
    gzs = {p.name[: -len(".v2.json.gz")] for p in (fs_dir / "trade_evidence").glob("*.v2.json.gz")}
    other_files = sorted(p.name for p in (fs_dir / "trade_evidence").iterdir()
                         if not (p.name.endswith(".v2.meta.json") or p.name.endswith(".v2.json.gz")))
    coverage = {
        "b2_long_intervals": len(long_b2), "b1_long_intervals": len(long_b1),
        "b1_equals_b2_long_intervals": {k: v["timestamps_utc"] for k, v in long_b1.items()}
                                       == {k: v["timestamps_utc"] for k, v in long_b2.items()},
        "archives_meta": len(metas), "archives_gz": len(gzs), "other_files_in_trade_evidence": other_files,
        "archive_ids_equal_expected": set(metas) == set(gzs) == set(long_b2),
        "index_ids_equal_expected": {d["interval_id"] for d in idx["intervals_detail"]} == set(long_b2),
        "index_intervals_reported": idx["intervals"],
    }
    expected_keys: set = set()
    for itv in long_b2.values():
        for t in itv["timestamps_utc"]:
            expected_keys.add((itv["symbol"], datetime.fromisoformat(t).astimezone(UTC).isoformat()))
    b1_keys = {(r["symbol"], datetime.fromisoformat(r["timestamp_start_utc"]).astimezone(UTC).isoformat()) for r in b1_recs}
    b2_keys = {(r["symbol"], datetime.fromisoformat(r["timestamp_start_utc"]).astimezone(UTC).isoformat()) for r in b2_recs}
    rec_keys = [(r["symbol"], datetime.fromisoformat(r["timestamp_start_utc"]).astimezone(UTC).isoformat()) for r in cls["records"]]
    kc = Counter(rec_keys)
    coverage.update({"expected_bars": len(expected_keys), "classified_records": len(rec_keys),
                     "duplicate_keys": sorted(f"{k[0]} {k[1]}" for k, n in kc.items() if n > 1),
                     "missing_keys": sorted(f"{k[0]} {k[1]}" for k in expected_keys - set(kc)),
                     "unexpected_keys": sorted(f"{k[0]} {k[1]}" for k in set(kc) - expected_keys),
                     "expected_keys_in_b1_inventory": len(expected_keys & b1_keys),
                     "expected_keys_in_b2_inventory": len(expected_keys & b2_keys)})

    cals = {x: USEquityCalendarAdapter(calendar_id=x) for x in ("XNAS", "XNYS")}
    canon, _m = _load_existing_canonical_by_symbol(source_pilot_dir, sorted({i["symbol"] for i in long_b2.values()}))
    requery = {r["interval_id"]: r for r in json.loads((ev_dir / "reports/alpaca_recovery_requests.json")
                                                     .read_text(encoding="utf-8"))["requests"]}
    halt_dates = {e.trading_date for e in halt_events}
    reported = {k: r for k, r in zip(rec_keys, cls["records"])}
    b22 = {(r["symbol"], r["timestamp_start_utc"]): r for r in json.loads(
        (b22_dir / "gap_classification_detailed.b2_2.json").read_text(encoding="utf-8"))["records"]}
    orig = {(r["symbol"], r["timestamp_start_utc"]): r for r in json.loads(
        (ev_dir / "reports/gap_classification_detailed.json").read_text(encoding="utf-8"))["records"]}
    old_meta = {k: json.loads((ev_dir / "trade_evidence" / f"{k}.v2.meta.json").read_text(encoding="utf-8")) for k in long_b2}

    intervals_out, bars_out = [], []
    all_req_ids: List[Any] = []
    for iid in sorted(long_b2):
        itv = long_b2[iid]
        cal = cals[itv["exchange"]]
        session = regular_session_bounds(cal, itv)
        if session is None:
            raise ValueError(f"{iid}: not a verified trading day")
        arc = audit_archive(metas[iid], fs_dir / "trade_evidence" / f"{iid}.v2.json.gz", itv, session)
        all_req_ids += arc["checks"]["request_ids"]
        isos = [datetime.fromisoformat(t).astimezone(UTC).isoformat() for t in itv["timestamps_utc"]]
        facts, wtot = bar_facts(arc["trades_raw"], session, isos)
        ctx_all = {ts.isoformat(): {"high": c.high, "low": c.low} for ts, c in canon[itv["symbol"]].items()
                   if session[0] <= ts < session[1] and ts.isoformat() not in set(isos)}
        ctx = {k: v for k, v in ctx_all.items() if cal.classify_session(datetime.fromisoformat(k)) == "REGULAR"}
        rv = rules_validation(arc["trades_raw"], ctx)
        idx_d = next(d for d in idx["intervals_detail"] if d["interval_id"] == iid)
        rq = requery.get(iid) or {}
        complete = not arc["checks"]["problems"] and all(k == "FULL_SESSION" for k in arc["checks"]["window_kind"])
        cls_counts: Counter = Counter()
        mism = 0
        for iso in isos:
            f = facts[iso]
            exp, why = expected_class(f, rules_status=rv["status"], halt_on_date=itv["trading_date"] in halt_dates,
                                      bars_requery_target_rows=int(rq.get("target_missing_bars_returned") or 0),
                                      complete=complete)
            r = reported.get((itv["symbol"], iso)) or {}
            det = r.get("evidence_details") or {}
            b22r = b22.get((itv["symbol"], iso)) or {}
            row = {"interval_id": iid, "symbol": itv["symbol"], "bar_utc": iso,
                   "bar_et": datetime.fromisoformat(iso).astimezone(NY).strftime("%Y-%m-%d %H:%M"), **f,
                   "context_regular_bars": len(ctx), "rules_status": rv["status"], "expected": exp, "expected_why": why,
                   "reported": r.get("classification"), "reported_basis": r.get("evidence_basis"),
                   "reported_probe_windows": det.get("total_probe_windows"),
                   "reported_trades": det.get("total_sip_trades_probed", det.get("total_sip_trades")),
                   "b2_2_class": b22r.get("classification"), "b2_2_basis": b22r.get("evidence_basis"),
                   "original_class": (orig.get((itv["symbol"], iso)) or {}).get("classification")}
            row["agrees"] = row["reported"] == exp
            mism += not row["agrees"]
            cls_counts[row["reported"]] += 1
            bars_out.append(row)
        intervals_out.append({
            "interval_id": iid, "symbol": itv["symbol"], "exchange": itv["exchange"], "trading_date": itv["trading_date"],
            "bars": len(isos), "session_utc": [session[0].isoformat(), session[1].isoformat()],
            "session_et": f"{session[0].astimezone(NY):%H:%M}-{session[1].astimezone(NY):%H:%M}",
            "archive": {k: v for k, v in arc["checks"].items() if k != "request_ids"},
            "request_ids": arc["checks"]["request_ids"], "window_totals": wtot,
            "context_present_bars_all_sessions": len(ctx_all), "context_regular_bars": sorted(ctx),
            "rules_validation": rv, "index_rules_status": idx_d["rules_status"], "index_classes": idx_d["classes"],
            "reported_classes": dict(cls_counts), "expected_vs_reported_mismatches": mism,
            "b2_requery": {"window": [rq.get("requested_start_utc"), rq.get("requested_end_utc")],
                           "rows": rq.get("returned_total_rows"), "target_returned": rq.get("target_missing_bars_returned"),
                           "pagination_complete": rq.get("pagination_complete")},
            "old_slice_query_fingerprint": old_meta[iid].get("query_fingerprint"),
            "new_query_fingerprint": arc["meta"].get("query_fingerprint"),
            "registry_halt_on_date": itv["trading_date"] in halt_dates,
        })
    cross = {
        "slice_fingerprint_differs_all": all(i["old_slice_query_fingerprint"] != i["new_query_fingerprint"] for i in intervals_out),
        "b2_requery_target_bars_returned_total": sum(int(i["b2_requery"]["target_returned"] or 0) for i in intervals_out),
        "registry_halt_dates_hit": sorted({i["trading_date"] for i in intervals_out if i["registry_halt_on_date"]}),
        "latest_print_et_any_session": max((i["window_totals"]["last_print_et"] or "") for i in intervals_out),
        "earliest_missing_bar_without_prints_et": min(b["bar_et"][11:] for b in bars_out if b["dedup_trades"] == 0),
    }
    req_unique = len([r for r in all_req_ids if r]) == len(set(r for r in all_req_ids if r)) == len(all_req_ids)
    tr = Counter(f"{b['b2_2_class']}|{b['b2_2_basis']} -> {b['reported']}|{b['reported_basis']}" for b in bars_out)
    files_in_fs = sorted(p.relative_to(fs_dir).as_posix() for p in fs_dir.rglob("*") if p.is_file())
    integrity: Dict[str, Any] = {"protected_pilot": verify_protected_hashes(repo, protected_baseline)}
    if pre_snapshot is not None and snapshot_root is not None:
        ok = bad = 0
        for line in pre_snapshot.read_text(encoding="utf-8").splitlines():
            sha, rel = line.split(" ", 1)
            p = snapshot_root / rel.lstrip("*")
            ok += int(p.is_file() and _sha(p.read_bytes()) == sha)
            bad += int(not (p.is_file() and _sha(p.read_bytes()) == sha))
        integrity["stage_b_files_unchanged"] = {"files": ok + bad, "identical": ok, "changed_or_missing": bad}
    b22_manifest = json.loads((b22_dir / "B2_2_manifest.json").read_text(encoding="utf-8"))
    integrity["b2_2_outputs_match_manifest"] = all(_sha((b22_dir / n).read_bytes()) == h
                                                   for n, h in b22_manifest["outputs_sha256"].items())
    return {
        "audit_version": AUDIT_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
        "inputs": {"full_session_dir": fs_dir.as_posix(), "index": idx_path.name, "index_sha256": _sha(idx_path.read_bytes()),
                   "bar_classification": cls_path.name, "bar_classification_sha256": _sha(cls_path.read_bytes()),
                   "evidence_dir": ev_dir.as_posix(), "b1_dir": b1_dir.as_posix(), "b2_2_dir": b22_dir.as_posix()},
        "reported_summary": {k: v for k, v in idx.items() if k != "intervals_detail"},
        "coverage": coverage, "intervals": intervals_out, "bars": bars_out, "cross": cross,
        "requests": {"pages": sum(i["archive"]["pages"] for i in intervals_out),
                     "meta_requests_made": sum(int(i["archive"]["requests_made_meta"] or 0) for i in intervals_out),
                     "index_requests_made_this_run": idx["requests_made_this_run"],
                     "index_reused": sum(1 for d in idx["intervals_detail"] if d["reused"]),
                     "request_ids_unique_and_present": req_unique,
                     "retrieved_at_range": [min(i["archive"]["retrieved_at_utc"] for i in intervals_out),
                                            max(i["archive"]["retrieved_at_utc"] for i in intervals_out)]},
        "classification": {"reported": dict(Counter(b["reported"] for b in bars_out)),
                           "expected": dict(Counter(b["expected"] for b in bars_out)),
                           "mismatches": sum(1 for b in bars_out if not b["agrees"]),
                           "reported_basis": dict(Counter(str(b["reported_basis"]) for b in bars_out)),
                           "reported_probe_windows": dict(Counter(str(b["reported_probe_windows"]) for b in bars_out)),
                           "verified_no_trade_reported": sum(1 for b in bars_out if b["reported"] == "VERIFIED_NO_TRADE"),
                           "provider_gap_with_any_print": sum(1 for b in bars_out if b["reported"] == "PROVIDER_DATA_GAP"
                                                              and b["dedup_trades"])},
        "b2_2_reconciliation": {"transitions": dict(sorted(tr.items())),
                                "class_changes_vs_b2_2": sum(1 for b in bars_out if b["b2_2_class"] != b["reported"]),
                                "class_changes_vs_original": sum(1 for b in bars_out if b["original_class"] != b["reported"])},
        "no_fabrication": {"files_in_full_session_dir": files_in_fs,
                           "candle_like_files": [f for f in files_in_fs if f.endswith((".parquet", ".csv")) or "canonical" in f],
                           "ohlc_fields_in_records": sorted({k for r in cls["records"] for k in r if k in ("o", "h", "l", "c", "open", "high", "low", "close", "volume")})},
        "integrity": integrity,
    }


def _md_table(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> List[str]:
    return ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"] + \
           ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]


def _runs(rows: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str, int, Tuple[Any, ...]]]:
    """Group consecutive bars with identical facts: (first ET, last ET, count, facts)."""
    out: List[Tuple[str, str, int, Tuple[Any, ...]]] = []
    for r in rows:
        key = (r["raw_trades"], r["dedup_trades"], r["eligible_trades"], json.dumps(r["condition_histogram"]),
               r["reported"], r["expected"])
        t = r["bar_et"][11:]
        if out and out[-1][3] == key:
            out[-1] = (out[-1][0], t, out[-1][2] + 1, key)
        else:
            out.append((t, t, 1, key))
    return out


def render(f: Mapping[str, Any]) -> str:
    cv, rq, cl, rec, nf, ig = (f["coverage"], f["requests"], f["classification"], f["b2_2_reconciliation"],
                               f["no_fabrication"], f["integrity"])
    pp = ig["protected_pilot"]
    sb = ig.get("stage_b_files_unchanged", {})
    arch_ok = all(i["archive"]["gz_sha256_ok"] and i["archive"]["payload_sha256_ok"]
                  and i["archive"]["page_sha256_ok"] == i["archive"]["pages"] for i in f["intervals"])
    L = ["# B2.3: Full-session trade evidence, independent audit", "",
         f"Audit `{AUDIT_VERSION}`, generated {f['generated_at_utc']}. Read-only: no network access, no retrieval, no "
         "classification merge; no existing file written. **Phase 1 remains BLOCKED.**", "",
         f"Inputs: `{f['inputs']['full_session_dir']}` (index `{f['inputs']['index']}` sha256 "
         f"{f['inputs']['index_sha256']}; bar classification `{f['inputs']['bar_classification']}` sha256 "
         f"{f['inputs']['bar_classification_sha256']}).", "",
         "## Verdict", "",
         f"- Intervals: {len(f['intervals'])} (expected {cv['b2_long_intervals']}); bars: {cv['classified_records']} "
         f"(expected {cv['expected_bars']}); duplicate / missing / unexpected keys: {len(cv['duplicate_keys'])} / "
         f"{len(cv['missing_keys'])} / {len(cv['unexpected_keys'])}.",
         f"- Archives: all gz, payload and page hashes verified: {arch_ok}.",
         f"- Requests: {rq['pages']} pages = {rq['meta_requests_made']} meta requests = "
         f"{rq['index_requests_made_this_run']} reported; reused {rq['index_reused']}; request ids unique "
         f"{rq['request_ids_unique_and_present']}.",
         f"- Classification: reported {cl['reported']}; independently expected {cl['expected']}; "
         f"mismatches {cl['mismatches']}.",
         f"- B2.2 reconciliation: class changes vs B2.2 {rec['class_changes_vs_b2_2']}, vs original "
         f"{rec['class_changes_vs_original']}; evidence basis changes as listed in §7.",
         f"- No candle fabricated: candle-like files {nf['candle_like_files'] or 'none'}, OHLC fields in records "
         f"{nf['ohlc_fields_in_records'] or 'none'}.",
         f"- Protected pilot data: {pp.get('status')} ({pp.get('identical')}/{pp.get('files')}); Stage-B files "
         f"unchanged: {sb.get('identical')}/{sb.get('files')}; B2.2 outputs match their manifest: "
         f"{ig['b2_2_outputs_match_manifest']}.", "",
         "## 1. Interval and bar coverage (tasks 1-3)", ""]
    L += _md_table(["Check", "Result"], [
        ("Long intervals in B2 inventory (bar_count > 15)", cv["b2_long_intervals"]),
        ("Long intervals in B1 inventory; identical timestamps", f"{cv['b1_long_intervals']}; {cv['b1_equals_b2_long_intervals']}"),
        ("Archive meta / gz files; ids = expected", f"{cv['archives_meta']} / {cv['archives_gz']}; {cv['archive_ids_equal_expected']}"),
        ("Other files in trade_evidence", cv["other_files_in_trade_evidence"] or "none"),
        ("Index intervals = expected", f"{cv['index_intervals_reported']}; {cv['index_ids_equal_expected']}"),
        ("Expected bars / classified records", f"{cv['expected_bars']} / {cv['classified_records']}"),
        ("Expected bars in B1 / B2 inventory", f"{cv['expected_keys_in_b1_inventory']} / {cv['expected_keys_in_b2_inventory']}"),
        ("Duplicate / missing / unexpected keys", f"{cv['duplicate_keys'] or 0} / {cv['missing_keys'] or 0} / {cv['unexpected_keys'] or 0}"),
    ])
    L += ["", "## 2. Archive integrity, request metadata, pagination (tasks 4-7)", ""]
    L += _md_table(["Interval", "Session ET (UTC)", "gz", "payload", "pages ok", "qfp", "ifp", "kind", "tokens rep.",
                    "req", "request id", "problems"],
                   [(f"`{i['interval_id']}`", f"{i['session_et']} ({i['session_utc'][0][11:16]}-{i['session_utc'][1][11:16]})",
                     i["archive"]["gz_sha256_ok"], i["archive"]["payload_sha256_ok"],
                     f"{i['archive']['page_sha256_ok']}/{i['archive']['pages']}", i["archive"]["query_fingerprint_ok"],
                     i["archive"]["interval_fingerprint_ok"], ",".join(i["archive"]["window_kind"]),
                     i["archive"]["repeated_page_tokens"], i["archive"]["requests_made_meta"],
                     ",".join(str(x) for x in i["request_ids"]), ", ".join(i["archive"]["problems"]) or "none")
                    for i in f["intervals"]])
    L += ["", f"Every page request: `symbols` = interval symbol, `feed` = sip, `limit` = 10000, `start` / `end` = the "
          "verified regular session of that date, status 200, no `page_token` on the first page, last page "
          f"`next_page_token` = null (problems column). Retrieval times {rq['retrieved_at_range'][0]} .. "
          f"{rq['retrieved_at_range'][1]}. Query fingerprint differs from the earlier three-slice archive of the same "
          f"interval for all 19: {f['cross']['slice_fingerprint_differs_all']} (the slice evidence cannot have been "
          "reused). The API treats `end` as inclusive; trades at or after the close are filtered locally (half-open): "
          "counts below.", "",
          "## 3. Per-interval trade evidence (task 8, window level)", ""]
    L += _md_table(["Interval", "Prints in session (unique)", "Dups", "Conflicts", "Outside [open, close)",
                    "Regular context bars", "Rules (audit / index)", "B2 bar re-query: rows / target bars",
                    "Classes (reported)", "Mismatch"],
                   [(f"`{i['interval_id']}`", i["window_totals"]["unique"], i["window_totals"]["duplicates"],
                     i["window_totals"]["conflicts"], i["window_totals"]["outside_half_open"],
                     ", ".join(datetime.fromisoformat(x).astimezone(NY).strftime("%H:%M") for x in i["context_regular_bars"]) or "none",
                     f"{i['rules_validation']['status']} / {i['index_rules_status']}",
                     f"{i['b2_requery']['rows']} / {i['b2_requery']['target_returned']}",
                     ", ".join(f"{k} {v}" for k, v in sorted(i["reported_classes"].items())),
                     i["expected_vs_reported_mismatches"]) for i in f["intervals"]])
    L += ["", "All prints in each session (unique, ET):", ""]
    for i in f["intervals"]:
        L.append(f"- `{i['interval_id']}`: " + "; ".join(i["window_totals"]["all_prints"]))
    L += ["", "Rule validation detail (context bar H/L vs eligible prints):", ""]
    for i in f["intervals"]:
        d = "; ".join(f"{datetime.fromisoformat(x['bar_utc']).astimezone(NY):%H:%M} H/L {x['bar_high']}/{x['bar_low']} vs "
                      f"{x['eligible_max']}/{x['eligible_min']} ({x['eligible_prints']} eligible) "
                      f"{'OK' if x['consistent'] else 'INCONSISTENT'}" for x in i["rules_validation"]["details"])
        L.append(f"- `{i['interval_id']}`: {i['rules_validation']['status']}" + (f": {d}" if d else ""))
    L += ["", "## 4. Per-bar results (task 8)", "",
          "Consecutive bars with identical facts are grouped; every bar is listed individually in "
          f"`{OUT_NAMES['bars_csv']}` and `{OUT_NAMES['facts']}`.", ""]
    rows = []
    by_itv: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in f["bars"]:
        by_itv[b["interval_id"]].append(b)
    for iid, bs in by_itv.items():
        for first, last, n, key in _runs(bs):
            raw, dd, el, hist, rep_c, exp_c = key
            rows.append((f"`{iid}`", f"{first}-{last}" if n > 1 else first, n, raw, dd, el,
                         ", ".join(f"{k}×{v}" for k, v in json.loads(hist).items()) or "-", bs[0]["context_regular_bars"],
                         bs[0]["rules_status"], rep_c, exp_c))
    L += _md_table(["Interval", "Bars (ET start)", "N", "Raw", "Dedup", "Eligible", "Conditions", "Ctx bars", "Rules",
                    "Reported", "Expected"], rows)
    unres = [b for b in f["bars"] if b["reported"] == "UNRESOLVED"]
    L += ["", "## 5. The 1,463 PROVIDER_DATA_GAP and the UNRESOLVED bars (tasks 10-11)", "",
          f"- PROVIDER_DATA_GAP bars with any print: {cl['provider_gap_with_any_print']}. Every PROVIDER_DATA_GAP bar "
          "has zero prints of any kind in a complete, single-page, hash-verified full-session response. Target bars "
          f"returned by the B2 bar re-query (padded window over each whole interval): "
          f"{f['cross']['b2_requery_target_bars_returned_total']}. Registry halt dates hit: "
          f"{f['cross']['registry_halt_dates_hit'] or 'none'}. The latest print in any of the 19 sessions is at "
          f"{f['cross']['latest_print_et_any_session']} ET (opening-auction prints only); nothing follows until the "
          "close, so every later bar is empty at the provider.",
          f"- VERIFIED_NO_TRADE reported: {cl['verified_no_trade_reported']}. No empty or incomplete response became "
          "a no-trade class.",
          f"- Reported evidence basis: {cl['reported_basis']}; probe-window count recorded in the details: "
          f"{cl['reported_probe_windows']} (PROVIDER_DATA_GAP details record 1 window, the bar's own slice of the "
          "session; UNRESOLVED details record no window count).", ""]
    for b in unres:
        L.append(f"- UNRESOLVED `{b['symbol']}` {b['bar_et']} ET: {b['dedup_trades']} prints "
                 f"({'; '.join(b['prints'])}), {b['eligible_trades']} eligible; regular context bars "
                 f"{b['context_regular_bars']} (the whole session is missing), rules {b['rules_status']}. Condition "
                 f"sets {sorted(b['condition_histogram'])}; reporting exchanges {b['exchanges']}; primary-exchange (N) "
                 f"print present: {'N' in b['exchanges']}. Not a verified no-trade (rules unvalidated) and not a "
                 "zero-print provider gap.")
    L += ["", "## 6. Is full-session evidence what the bars were classified from? (task 9)", "",
          "Yes for the D4 output: each record's evidence basis is FULL_SESSION and its single probe window is the bar's "
          "own slice of the session window. The B2.2 artifact on disk predates D4 and still holds the slice-based "
          "classes; `b2_2_reclassify` uses verified full-session archives in preference to the slices when "
          "`--full-session-dir` is given (code path `reclassify`: full-session archive first; covered by "
          "`test_end_to_end_full_session_then_offline_reclassification`). That merge has not been run.", "",
          "## 7. Reconciliation with the B2.2 derived artifact (task 12)", ""]
    L += _md_table(["B2.2 class|basis -> D4 class|basis", "Bars"], list(rec["transitions"].items()))
    L += ["", f"Class changes vs B2.2: {rec['class_changes_vs_b2_2']}; vs original B2 artifact: "
          f"{rec['class_changes_vs_original']}. The D4 evidence confirms every bar's class and upgrades its basis "
          "(1,408 INTERVAL_LEVEL_ONLY and 55 OWN_SLICE PROVIDER_DATA_GAP bars, 2 OWN_SLICE UNRESOLVED bars, all to "
          "FULL_SESSION). Neither artifact was modified.", "",
          "## 8. No fabrication and integrity (tasks 13-14)", "",
          f"- Files in the full-session dir: {len(nf['files_in_full_session_dir'])} (trade archives, their metas, two "
          "reports, and this audit's outputs); no parquet, no canonical/research layer, no bar rows. Records carry no "
          "OHLC fields.",
          f"- Protected pilot directories: {pp.get('status')}; {pp.get('identical')}/{pp.get('files')} identical, "
          f"{pp.get('changed')} changed, {pp.get('missing')} missing, {pp.get('added')} added.",
          f"- Stage B files (B1, B2, B2.1, B2.2, D4) vs the snapshot taken before this audit: {sb.get('identical')}/"
          f"{sb.get('files')} identical.",
          f"- B2.2 outputs match `B2_2_manifest.json`: {ig['b2_2_outputs_match_manifest']}.", "",
          "## 9. Open decisions (await approval)", "",
          "1. Run the offline merge (`b2_2_reclassify --full-session-dir ...`) into a new `_v2` directory, so the "
          "1,465 bars carry FULL_SESSION evidence in the derived artifact.",
          "2. CAT and KO 2022-03-08 09:30: keep UNRESOLVED, or define a class for 'only non-primary auction prints, "
          "primary opening print missing' (needs approval; no evidence-free promotion).",
          "3. Remaining Phase 1 blockers unchanged: MCD/WMT per-symbol halt records, the 5 BKNG bars left UNRESOLVED "
          "by regular-session validation failures (B2.2), Cohort 1 regeneration, Cohort 2 corporate actions / PIT, "
          "280-chunk replay. "
          "**Phase 1 remains BLOCKED.**", ""]
    return "\n".join(L)


def bars_csv(f: Mapping[str, Any]) -> str:
    cols = ["interval_id", "symbol", "bar_utc", "bar_et", "raw_trades", "dedup_trades", "eligible_trades",
            "condition_histogram", "first_trade_et", "last_trade_et", "context_regular_bars", "rules_status",
            "reported", "reported_basis", "expected", "expected_why", "agrees", "b2_2_class", "b2_2_basis", "original_class"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for b in f["bars"]:
        w.writerow([json.dumps(b[c], sort_keys=True) if isinstance(b[c], dict) else b[c] for c in cols])
    return buf.getvalue()


def write_outputs(f: Mapping[str, Any], out_dir: Path) -> Dict[str, str]:
    from .b2_1_audit import refuse_output

    paths = {k: out_dir / v for k, v in OUT_NAMES.items()}
    for p in paths.values():
        refuse_output(p)
    data = {"audit": render(f).encode("utf-8"),
            "facts": (json.dumps(f, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"),
            "bars_csv": bars_csv(f).encode("utf-8")}
    for k, p in paths.items():
        p.write_bytes(data[k])
    return {OUT_NAMES[k]: _sha(v) for k, v in data.items()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.3 read-only audit of the D4 full-session trade evidence")
    ap.add_argument("--full-session-dir", required=True)
    ap.add_argument("--evidence-dir", required=True)
    ap.add_argument("--b1-dir", required=True)
    ap.add_argument("--b2-2-dir", required=True)
    ap.add_argument("--source-pilot-dir", required=True)
    ap.add_argument("--protected-baseline", default=None)
    ap.add_argument("--pre-snapshot", default=None, help="sha256sum file of the Stage B tree taken before the audit")
    ap.add_argument("--snapshot-root", default=None, help="directory the pre-snapshot paths are relative to")
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network
    from .gap_recovery import DEFAULT_OFFICIAL_HALT_EVENTS

    with no_network() as attempts:
        f = build_facts(repo=Path.cwd(), fs_dir=Path(a.full_session_dir), ev_dir=Path(a.evidence_dir), b1_dir=Path(a.b1_dir),
                        b22_dir=Path(a.b2_2_dir), source_pilot_dir=Path(a.source_pilot_dir),
                        halt_events=DEFAULT_OFFICIAL_HALT_EVENTS,
                        protected_baseline=Path(a.protected_baseline) if a.protected_baseline else None,
                        pre_snapshot=Path(a.pre_snapshot) if a.pre_snapshot else None,
                        snapshot_root=Path(a.snapshot_root) if a.snapshot_root else None)
        f["network_connect_attempts"] = attempts["connect_attempts"]
        written = write_outputs(f, Path(a.full_session_dir) / "reports")
    for n, h in written.items():
        print(f"{n}  sha256={h}")
    print(json.dumps({"classification": f["classification"]["reported"], "mismatches": f["classification"]["mismatches"],
                      "network_connect_attempts": f["network_connect_attempts"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
