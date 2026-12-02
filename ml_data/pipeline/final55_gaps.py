"""Phase 1 closure Task 4: missing-bar inventory, SIP trade evidence and classification for the 55 additional instruments.

Works on the canonical-v2 layout written by ``final55_download`` (lifecycle segments, ``v2_<sym>_<year>[_s<k>]``) and
uses the same evidence primitives and classifier as the approved Cohort 1 / Cohort 2 runs:

* ``inventory`` (offline): every expected REGULAR-session 5m bar of each canonical segment (verified XNAS / XNYS
  calendars, early closes honoured) that the canonical data lacks. For instruments LISTED_AFTER_BOUNDARY, expected bars
  before the instrument's first SIP regular-session bar are kept apart as a pre-listing window (they are classified
  only from trade evidence, never from the timestamp difference). SPY (NYSE Arca, no archived calendar provenance) is
  raw-only and is not inventoried.
* ``collect`` (NETWORK, user-run in a foreground window): one ``/v2/stocks/trades`` evidence archive per contiguous
  missing interval (FULL_WINDOW with context padding for <= 15 bars, one FULL_SESSION window for longer intervals:
  the approved D1/D4 plan) and one trades query per pre-listing window. Verified archives are reused (resumable);
  every item is isolated (a failure is recorded and the run continues); the client retries 429 / 5xx with bounded
  backoff; requests are throttled. Exit code 3 if anything is unresolved.
* ``classify`` (offline, sockets blocked): every bar from its own archived evidence with the cancel-aware eligibility
  semantics (v2), regular-session context only, the D1 MWCB edge rule, and the official halt registry. A pre-listing
  window is PRE_LISTING_OR_POST_DELISTING only if its archive is complete and holds zero prints for the symbol.

Outputs go to a NEW directory; inputs are never modified.

    python -m ml_data.pipeline.final55_gaps inventory --output-dir local_market_data/phase1_final55_gaps_v1
    python -m ml_data.pipeline.final55_gaps collect   --output-dir local_market_data/phase1_final55_gaps_v1   (network)
    python -m ml_data.pipeline.final55_gaps classify  --output-dir local_market_data/phase1_final55_gaps_v1 \
        --classification-dir local_market_data/phase1_final55_gaps_v1/classification_v1
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import trade_evidence as TE

UTC = timezone.utc
BAR = timedelta(minutes=5)
VERSION = "final55-gaps-v1"
CANONICAL_MICS = ("XNAS", "XNYS")
PRE_LISTING_MAX_PAGES = 50


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _local(p: str, root: Path) -> Path:
    q = Path(p)
    if q.is_file():
        return q
    s = p.replace("\\", "/")
    i = s.find(root.name + "/")
    return root.parent / s[i:] if i >= 0 else q


def _check_out(out: Path, *sources: Path) -> None:
    o = out.resolve()
    if any(part.lower().startswith("pilot_sip_") for part in o.parts):
        raise ValueError(f"refusing to write inside a pilot_sip_* directory: {o}")
    for s in sources:
        r = s.resolve()
        if o == r or r in o.parents:
            raise ValueError(f"refusing to write inside source directory {r}")


def latest_download_status(root: Path) -> Dict[str, Any]:
    files = sorted((root / "reports").glob("download_status.*.json"))
    if not files:
        raise FileNotFoundError(f"no download status report under {root / 'reports'}")
    return json.loads(files[-1].read_text(encoding="utf-8"))


def canonical_rows(root: Path, segment: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
    """Rows of one canonical 5m segment (hash-verified against its manifest), the manifest, and the manifest sha256."""
    import pyarrow.parquet as pq

    mp = root / "canonical" / "manifests" / f"{segment}_can_5m" / "v2.json"
    mb = mp.read_bytes()
    man = json.loads(mb)
    rows: List[Dict[str, Any]] = []
    for fp in man["file_paths"]:
        lp = _local(fp, root)
        if _sha(lp.read_bytes()) != man["file_sha256s"][fp]:
            raise ValueError(f"{segment}: parquet hash mismatch {lp}")
        rows += pq.read_table(lp, columns=["timestamp_start_utc", "high", "low", "trading_session"]).to_pylist()
    if len(rows) != int(man["row_count"]):
        raise ValueError(f"{segment}: row count {len(rows)} != manifest {man['row_count']}")
    return rows, man, _sha(mb)


def _raw_meta_for(root: Path, sym: str, s0: str, s1: str) -> Tuple[str, str]:
    for m in (root / "raw" / "us_5m_sip").glob(f"{sym}_5m_sip_*.meta.json"):
        b = m.read_bytes()
        d = json.loads(b)
        if d.get("symbol") == sym and d["requested_start_utc"] == s0 and d["requested_end_utc"] == s1:
            return str(m.relative_to(root.parent)).replace("\\", "/"), _sha(b)
    raise FileNotFoundError(f"{sym} {s0}..{s1}: raw meta not found")


def _listing_basis(master_dir: Path) -> Dict[str, Dict[str, Any]]:
    adj = json.loads((master_dir / "identity_adjudication_v4.json").read_text(encoding="utf-8"))
    return {s: {"basis": a["listing"]["basis"], "status": a["status"], **a["listing"]} for s, a in adj["equities_53"].items()}


# --------------------------------------------------------------------------------------------------- inventory
def inventory(*, root: Path, master_dir: Path, output_dir: Path) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..us.historical import expected_us_session_timestamps
    from .gap_recovery import NY_TZ, MissingCandleRecord, build_contiguous_intervals

    _check_out(output_dir, root)
    inv_dir = output_dir / "inventory"
    if inv_dir.exists() and any(inv_dir.iterdir()):
        raise FileExistsError(f"{inv_dir} already holds files")
    st = latest_download_status(root)
    basis = _listing_basis(master_dir)
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in CANONICAL_MICS}
    by_sym: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for r in st["results"]:
        by_sym[r["symbol"]].append(r)
    records: List[Any] = []
    pre_windows: List[Dict[str, Any]] = []
    per_symbol: Dict[str, Any] = {}
    not_inventoried: Dict[str, str] = {}
    for sym, segs in sorted(by_sym.items()):
        if not all(s["canonical"] for s in segs):
            not_inventoried[sym] = "RAW_ONLY: no archived calendar provenance for its listing exchange"
            continue
        segs = sorted(segs, key=lambda s: s["window"][0])
        present: Dict[str, set] = {}
        seg_info = []
        first_regular: Optional[datetime] = None
        for s in segs:
            rows, man, msha = canonical_rows(root, s["segment"])
            reg = {r["timestamp_start_utc"].astimezone(UTC) for r in rows if r["trading_session"] == "REGULAR"}
            present[s["segment"]] = reg
            if reg:
                first_regular = min(reg) if first_regular is None else min(first_regular, min(reg))
            seg_info.append((s, man, msha))
        lb = basis.get(sym, {"basis": "ACTIVE_AT_BOUNDARY"})
        counts = Counter()
        for s, man, msha in seg_info:
            mic = s["exchange_mic"]
            cal = cals[mic]
            s0, s1 = (datetime.fromisoformat(w) for w in s["window"])
            expected = expected_us_session_timestamps(cal.inner, "5Min", s0, s1, require_verified=True)
            raw_meta, raw_sha = _raw_meta_for(root, sym, s["window"][0], s["window"][1])
            miss = sorted(t for t in expected if t not in present[s["segment"]])
            pre = [t for t in miss if lb["basis"] == "LISTED_AFTER_BOUNDARY" and first_regular is not None and t < first_regular]
            if pre:
                pre_windows.append({"window_id": f"{sym}_PRE_LISTING", "symbol": sym, "exchange": mic,
                                    "instrument_id": man["instrument_ids"][0], "segment": s["segment"],
                                    "start_utc": s0.isoformat(), "end_utc": first_regular.isoformat(),   # type: ignore[union-attr]
                                    "registration_date": lb.get("registration_date"),
                                    "expected_regular_bars": [t.isoformat() for t in pre]})
            counts["expected"] += len(expected)
            counts["pre_listing"] += len(pre)
            for t in miss:
                if t in pre:
                    continue
                ny0, ny1 = t.astimezone(NY_TZ), (t + BAR).astimezone(NY_TZ)
                records.append(MissingCandleRecord(
                    instrument_id=man["instrument_ids"][0], symbol=sym, exchange=mic, year=int(ny0.year),
                    timestamp_start_utc=t.isoformat(), timestamp_end_utc=(t + BAR).isoformat(),
                    timestamp_start_ny=ny0.isoformat(), timestamp_end_ny=ny1.isoformat(),
                    trading_date=ny0.date().isoformat(), trading_session="REGULAR",
                    calendar_version=str(cal.calendar_version), source_dataset_id=s["segment"],
                    source_manifest_id=f"{s['segment']}_can_5m/v2", source_manifest_sha256=msha,
                    raw_meta_path=raw_meta, raw_meta_sha256=raw_sha))
                counts["missing"] += 1
        per_symbol[sym] = {**counts, "first_regular_bar_utc": first_regular.isoformat() if first_regular else None,
                           "listing_basis": lb["basis"], "identity_status": lb.get("status", "VERIFIED")}
    intervals = build_contiguous_intervals(records)
    summary = {"version": VERSION, "root": root.as_posix(), "master_dir": master_dir.as_posix(),
               "download_status_generated_at": st["generated_at_utc"], "instruments_inventoried": len(per_symbol),
               "not_inventoried": not_inventoried, "missing_bars": len(records),
               "pre_listing_bars": sum(len(w["expected_regular_bars"]) for w in pre_windows),
               "intervals": len(intervals),
               "intervals_long": sum(1 for i in intervals if i["bar_count"] > TE.D1_FULL_WINDOW_MAX_BARS),
               "pre_listing_windows": len(pre_windows), "per_symbol": per_symbol}
    inv_dir.mkdir(parents=True, exist_ok=True)
    files = {"missing_candle_inventory.json": _dump({"version": VERSION, "records": [asdict(r) for r in records]}),
             "missing_intervals.json": _dump({"version": VERSION, "intervals": intervals}),
             "pre_listing_windows.json": _dump({"version": VERSION, "windows": pre_windows}),
             "inventory_summary.json": _dump(summary)}
    for n, b in files.items():
        (inv_dir / n).write_bytes(b)
    (inv_dir / "inventory_manifest.json").write_bytes(_dump({"version": VERSION, "files_sha256": {n: _sha(b) for n, b in files.items()}}))
    return summary


# --------------------------------------------------------------------------------------------------- shared evidence helpers
def _context_bars(root: Path, segs_by_sym: Mapping[str, Sequence[str]], sym: str) -> Dict[datetime, Any]:
    out: Dict[datetime, Any] = {}
    for seg in segs_by_sym[sym]:
        rows, _m, _s = canonical_rows(root, seg)
        for r in rows:
            if r["trading_session"] == "REGULAR":
                out[r["timestamp_start_utc"].astimezone(UTC)] = SimpleNamespace(high=r["high"], low=r["low"])
    return out


def _plan(itv: Mapping[str, Any], cal: Any) -> Dict[str, Any]:
    from .b2_2_reclassify import regular_session_bounds

    long_ = int(itv["bar_count"]) > TE.D1_FULL_WINDOW_MAX_BARS
    sb = regular_session_bounds(cal, itv) if long_ else None
    if long_ and sb is None:
        raise ValueError(f"{itv['interval_id']}: trading day not in the verified calendar")
    return {"full_window_max_bars": TE.D1_FULL_WINDOW_MAX_BARS, "session_bounds": sb}


def _context_window(itv: Mapping[str, Any], plan: Mapping[str, Any]) -> Tuple[datetime, datetime]:
    if plan["session_bounds"] is not None:
        return plan["session_bounds"][0], plan["session_bounds"][1]
    t0 = datetime.fromisoformat(itv["interval_start_utc"]).astimezone(UTC)
    t1 = datetime.fromisoformat(itv["interval_end_utc"]).astimezone(UTC)
    return t0 - BAR * TE.CONTEXT_BARS - BAR, t1 + BAR * TE.CONTEXT_BARS + BAR


def pre_listing_fingerprint(w: Mapping[str, Any], provider_host: str) -> str:
    return _sha(json.dumps({"version": VERSION, "symbol": w["symbol"], "endpoint": TE.TRADES_PATH, "feed": "sip",
                            "start": w["start_utc"], "end": w["end_utc"], "provider_host": provider_host},
                           sort_keys=True, separators=(",", ":")).encode())


def verify_pre_listing_archive(d: Path, w: Mapping[str, Any], provider_host: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Hash-verified archive of one pre-listing window (``provider_host`` None: the host recorded in its meta)."""
    mp, gp = d / f"{w['window_id']}.meta.json", d / f"{w['window_id']}.json.gz"
    if not mp.is_file() or not gp.is_file():
        return None, "NO_ARCHIVE"
    meta = json.loads(mp.read_text(encoding="utf-8"))
    gz = gp.read_bytes()
    if _sha(gz) != meta.get("raw_gz_sha256"):
        return None, "GZ_HASH_MISMATCH"
    raw = gzip.decompress(gz)
    if _sha(raw) != meta.get("raw_payload_sha256"):
        return None, "PAYLOAD_HASH_MISMATCH"
    if meta.get("query_fingerprint") != pre_listing_fingerprint(w, provider_host or str(meta.get("provider_host"))):
        return None, "QUERY_FINGERPRINT_MISMATCH"
    payload = json.loads(raw)
    for pg in payload["pages"]:
        if _sha(TE._canon(pg["body"])) != pg["body_sha256"]:
            return None, "PAGE_HASH_MISMATCH"
    return payload, "OK"


class _Throttled:
    def __init__(self, client: Any, rps: float) -> None:
        self.client, self.min_dt, self.last, self.requests = client, 1.0 / max(rps, 0.1), 0.0, 0
        self.data_base_url = str(getattr(client, "data_base_url", "https://data.alpaca.markets"))

    def request(self, *a: Any, **k: Any) -> Any:
        wait = self.last + self.min_dt - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        self.requests += 1
        return self.client.request(*a, **k)


# --------------------------------------------------------------------------------------------------- collect (network)
def collect(*, root: Path, output_dir: Path, client: Any, provider_host: str = "https://data.alpaca.markets",
            log: Callable[[str], None] = print, max_pages: int = TE.FULL_SESSION_MAX_PAGES) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from .b2_2_reclassify import _context_for

    _check_out(output_dir, root)
    inv = output_dir / "inventory"
    intervals = json.loads((inv / "missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    windows = json.loads((inv / "pre_listing_windows.json").read_text(encoding="utf-8"))["windows"]
    st = latest_download_status(root)
    segs_by_sym: Dict[str, List[str]] = defaultdict(list)
    for r in st["results"]:
        if r["canonical"]:
            segs_by_sym[r["symbol"]].append(r["segment"])
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in CANONICAL_MICS}
    te_dir, pl_dir = output_dir / "trade_evidence", output_dir / "pre_listing_evidence"
    pl_dir.mkdir(parents=True, exist_ok=True)
    status: List[Dict[str, Any]] = []
    ctx_cache: Dict[str, Dict[datetime, Any]] = {}
    requests = 0
    for n, itv in enumerate(intervals, 1):
        sym = itv["symbol"]
        rec: Dict[str, Any] = {"item": itv["interval_id"], "kind": "INTERVAL", "bars": itv["bar_count"]}
        try:
            cal = cals[itv["exchange"]]
            plan = _plan(itv, cal)
            if sym not in ctx_cache:
                ctx_cache.clear()
                ctx_cache[sym] = _context_bars(root, segs_by_sym, sym)
            a, b = _context_window(itv, plan)
            ev = TE.collect_trade_evidence(client=client, interval=itv, out_dir=str(te_dir),
                                           context_bars=_context_for(ctx_cache[sym], a, b),
                                           full_window_max_bars=plan["full_window_max_bars"], provider_host=provider_host,
                                           max_pages=max_pages, session_bounds=plan["session_bounds"],
                                           session_of=cal.classify_session,
                                           eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2)
            requests += int(ev["requests_made"])
            complete = bool(ev["all_windows_complete"])
            rec.update(state=("REUSED_VERIFIED" if ev["reused"] else "ARCHIVED_THIS_RUN") if complete else "INCOMPLETE_PAGINATION",
                       window_kinds=ev["window_kinds"], requests=ev["requests_made"])
        except Exception as exc:  # noqa: BLE001 - isolate the item, record it, continue
            rec.update(state="FAILED", error=f"{type(exc).__name__}: {str(exc)[:300]}")
        status.append(rec)
        if n % 25 == 0 or rec["state"] not in ("REUSED_VERIFIED", "ARCHIVED_THIS_RUN"):
            log(f"[final55-gaps] {n}/{len(intervals)} {itv['interval_id']} {rec['state']} requests_this_run={requests}")
    for w in windows:
        rec = {"item": w["window_id"], "kind": "PRE_LISTING_WINDOW"}
        try:
            payload, why = verify_pre_listing_archive(pl_dir, w, provider_host)
            if payload is not None:
                rec.update(state="REUSED_VERIFIED" if payload["pagination_complete"] else "INCOMPLETE_PAGINATION")
            else:
                if client is None:
                    raise RuntimeError(f"no reusable archive ({why}) and no client")
                res = TE.fetch_window_pages(client, symbol=w["symbol"], start=datetime.fromisoformat(w["start_utc"]),
                                            end=datetime.fromisoformat(w["end_utc"]), max_pages=PRE_LISTING_MAX_PAGES)
                requests += len(res["pages"])
                payload = {"version": VERSION, "window": w, **res}
                raw = TE._canon(payload)
                gz = gzip.compress(raw, compresslevel=6, mtime=0)
                TE._atomic_write(pl_dir / f"{w['window_id']}.json.gz", gz)
                meta = {"version": VERSION, "window_id": w["window_id"], "symbol": w["symbol"],
                        "query_fingerprint": pre_listing_fingerprint(w, provider_host), "provider_host": provider_host,
                        "raw_gz_sha256": _sha(gz), "raw_payload_sha256": _sha(raw), "requests_made": len(res["pages"]),
                        "request_ids": [p.get("request_id") for p in res["pages"]],
                        "retrieved_at_utc": datetime.now(UTC).isoformat(), "rejected_previous_evidence": None if why == "NO_ARCHIVE" else why}
                TE._atomic_write(pl_dir / f"{w['window_id']}.meta.json", _dump(meta))
                rec.update(state="ARCHIVED_THIS_RUN" if res["pagination_complete"] else "INCOMPLETE_PAGINATION",
                           requests=len(res["pages"]), error=res.get("error"))
        except Exception as exc:  # noqa: BLE001
            rec.update(state="FAILED", error=f"{type(exc).__name__}: {str(exc)[:300]}")
        status.append(rec)
        log(f"[final55-gaps] pre-listing {w['window_id']} {rec['state']} requests_this_run={requests}")
    unresolved = [s["item"] for s in status if s["state"] not in ("REUSED_VERIFIED", "ARCHIVED_THIS_RUN")]
    summ = {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "items": len(status),
            "state_counts": dict(Counter(s["state"] for s in status)), "requests_made_this_run": requests,
            "unresolved": unresolved, "status": status}
    (output_dir / "reports").mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (output_dir / "reports" / f"collection_status.{stamp}.json").write_bytes(_dump(summ))
    return summ


# --------------------------------------------------------------------------------------------------- classify (offline)
def classify(*, root: Path, output_dir: Path, classification_dir: Path, provider_host: Optional[str] = None) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from .b2_2_reclassify import _context_for, classify_interval_records, load_interval_evidence
    from .gap_recovery import DEFAULT_OFFICIAL_HALT_EVENTS, MissingCandleRecord
    from .gap_reports import CLASS_ORDER

    _check_out(classification_dir, root)
    if classification_dir.exists() and any(classification_dir.iterdir()):
        raise FileExistsError(f"{classification_dir} already holds files")
    inv = output_dir / "inventory"
    inv_files = {n: _sha((inv / n).read_bytes()) for n in ("missing_candle_inventory.json", "missing_intervals.json",
                                                           "pre_listing_windows.json")}
    recs = [MissingCandleRecord(**r) for r in json.loads((inv / "missing_candle_inventory.json").read_text(encoding="utf-8"))["records"]]
    intervals = json.loads((inv / "missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    windows = json.loads((inv / "pre_listing_windows.json").read_text(encoding="utf-8"))["windows"]
    st = latest_download_status(root)
    segs_by_sym: Dict[str, List[str]] = defaultdict(list)
    for r in st["results"]:
        if r["canonical"]:
            segs_by_sym[r["symbol"]].append(r["segment"])
    by_itv: Dict[Tuple[str, str], List[Any]] = defaultdict(list)
    ts_to_itv = {(i["symbol"], t): i["interval_id"] for i in intervals for t in i["timestamps_utc"]}
    for r in recs:
        by_itv[ts_to_itv[(r.symbol, r.timestamp_start_utc)]].append(r)
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in CANONICAL_MICS}
    rows: List[Dict[str, Any]] = []
    edge_log: List[Dict[str, Any]] = []
    rules: List[Dict[str, Any]] = []
    ctx: Dict[str, Dict[datetime, Any]] = {}
    for itv in intervals:
        sym = itv["symbol"]
        cal = cals[itv["exchange"]]
        plan = _plan(itv, cal)
        if sym not in ctx:
            ctx.clear()
            ctx[sym] = _context_bars(root, segs_by_sym, sym)
        a, b = _context_window(itv, plan)
        evidence, why = load_interval_evidence(itv=itv, ev_dir=output_dir / "trade_evidence", plan_kwargs=plan,
                                               context_bars=_context_for(ctx[sym], a, b), session_of=cal.classify_session,
                                               eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2)
        rv = (evidence or {}).get("rules_validation") or {}
        rules.append({"interval_id": itv["interval_id"], "status": rv.get("status", f"UNUSABLE:{why}")})
        rows += classify_interval_records(records=sorted(by_itv[itv["interval_id"]], key=lambda r: r.timestamp_start_utc),
                                          evidence=evidence, evidence_problem=why, calendar=cal,
                                          halt_events=DEFAULT_OFFICIAL_HALT_EVENTS, edge_log=edge_log,
                                          eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2)
    pre_rows: List[Dict[str, Any]] = []
    for w in windows:
        payload, why = verify_pre_listing_archive(output_dir / "pre_listing_evidence", w, provider_host)
        trades = 0
        if payload is not None:
            for pg in payload["pages"]:
                trades += len(((pg["body"] or {}).get("trades") or {}).get(w["symbol"]) or [])
        complete = payload is not None and bool(payload.get("pagination_complete"))
        cls = "PRE_LISTING_OR_POST_DELISTING" if complete and trades == 0 else "UNRESOLVED"
        reason = ("SIP trade query over [registration lower bound, first SIP regular-session bar) is complete and holds "
                  "zero prints for the symbol" if cls != "UNRESOLVED" else
                  (f"pre-listing evidence unusable: {why}" if payload is None else
                   ("pagination incomplete" if not complete else f"{trades} prints before the first SIP bar")))
        for t in w["expected_regular_bars"]:
            t_end = (datetime.fromisoformat(t) + BAR).isoformat()
            pre_rows.append({"symbol": w["symbol"], "instrument_id": w["instrument_id"], "exchange": w["exchange"],
                             "timestamp_start_utc": t, "timestamp_end_utc": t_end, "trading_session": "REGULAR",
                             "classification": cls, "evidence_basis": "PRE_LISTING_WINDOW",
                             "interval_id": w["window_id"], "source_dataset_id": w["segment"],
                             "evidence_details": {"reason": reason, "prints": trades,
                                                  "window": [w["start_utc"], w["end_utc"]],
                                                  "registration_date": w["registration_date"]}})
    allrows = sorted(rows + pre_rows, key=lambda r: (r["symbol"], r["timestamp_start_utc"]))
    counts = Counter(r["classification"] for r in allrows)
    summary = {"version": VERSION, "total_bars": len(allrows), "inventory_missing_bars": len(recs),
               "pre_listing_bars": len(pre_rows), "counts": {c: counts.get(c, 0) for c in CLASS_ORDER},
               "by_symbol": {s: dict(sorted(Counter(r["classification"] for r in allrows if r["symbol"] == s).items()))
                             for s in sorted({r["symbol"] for r in allrows})},
               "evidence_basis": dict(sorted(Counter(f"{r['classification']}|{r['evidence_basis']}" for r in allrows).items())),
               "rules_status": dict(Counter(x["status"] for x in rules)),
               "mwcb_edge_decisions": {"evaluated": len(edge_log), "promoted": sum(1 for d in edge_log if d["promoted"])},
               "eligibility_semantics": TE.ELIGIBILITY_SEMANTICS_V2}
    outputs = {"gap_classification_detailed.json": _dump({"version": VERSION, "total": len(allrows), "records": allrows}),
               "gap_classification_summary.json": _dump(summary),
               "mwcb_edge_decisions.json": _dump({"version": VERSION, "decisions": edge_log}),
               "rules_validation.json": _dump({"version": VERSION, "intervals": rules})}
    classification_dir.mkdir(parents=True, exist_ok=True)
    for n, bb in outputs.items():
        (classification_dir / n).write_bytes(bb)
    (classification_dir / "classification_manifest.json").write_bytes(_dump({
        "version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "inventory_sha256": inv_files,
        "outputs_sha256": {n: _sha(bb) for n, bb in outputs.items()}, "network_requests": 0}))
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="final55 missing bars: inventory / collect (network) / classify")
    ap.add_argument("stage", choices=("inventory", "collect", "classify"))
    ap.add_argument("--root", default="local_market_data/phase1_final55_v2")
    ap.add_argument("--master-dir", default="local_market_data/phase1_closure_v1/security_master_v4_1")
    ap.add_argument("--output-dir", default="local_market_data/phase1_final55_gaps_v1")
    ap.add_argument("--classification-dir", default=None)
    ap.add_argument("--rps", type=float, default=3.0)
    ap.add_argument("--dotenv", default=".env")
    a = ap.parse_args(argv)
    root, out = Path(a.root), Path(a.output_dir)
    if a.stage == "inventory":
        s = inventory(root=root, master_dir=Path(a.master_dir), output_dir=out)
        print(json.dumps({k: v for k, v in s.items() if k != "per_symbol"}, indent=2))
        return 0
    if a.stage == "classify":
        from .b2_2_reclassify import no_network

        with no_network():
            s = classify(root=root, output_dir=out, classification_dir=Path(a.classification_dir or out / "classification_v1"))
        print(json.dumps({k: v for k, v in s.items() if k != "by_symbol"}, indent=2))
        return 0
    from .pilot_sip import _load_dotenv
    from .runner import build_default_alpaca_client

    _load_dotenv(a.dotenv)
    c = build_default_alpaca_client()
    if c is None:
        raise RuntimeError("Alpaca credentials missing (.env ALPACA_KEY_ID / ALPACA_SECRET_KEY)")
    tc = _Throttled(c, a.rps)
    s = collect(root=root, output_dir=out, client=tc, provider_host=tc.data_base_url, log=lambda m: print(m, flush=True))
    print(json.dumps({k: v for k, v in s.items() if k != "status"}, indent=2))
    return 0 if not s["unresolved"] else 3


if __name__ == "__main__":
    sys.exit(main())
