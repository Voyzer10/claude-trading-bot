"""Phase 1 closure Task 5: local canonical-v2 adjusted 5m series vs Alpaca adjusted 5m bars.

* ``plan`` (offline): one window [ex - 5 days, ex + 3 days] around every split, reverse split, spin-off and special
  dividend of the built cohorts, plus each symbol's latest ordinary dividend; overlapping windows are merged.
* ``fetch`` (NETWORK, user-run, foreground): for every window ``/v2/stocks/bars`` (SIP, 5Min) with adjustment
  raw / split / dividend / split,dividend / all. Every page body is archived with its sha256 and request id;
  verified archives are reused (resumable); items are isolated; exit code 3 if anything is unresolved.
* ``compare`` (offline): local RAW canonical bars and local adjusted datasets vs the archived Alpaca bars.
  Alpaca adjusts as of the retrieval date, the local research series as of 2026-11-27, so a dividend paid after
  2026-11-27 shifts every Alpaca dividend-adjusted bar by one constant factor: besides the absolute difference the
  comparison reports the step of the local/Alpaca ratio ACROSS the event (constant ratio = same event factor).
  Spin-offs without archived valuation evidence are never FULLY_ADJUSTED locally (reported as RESTRICTED); the
  factor Alpaca applies is recorded as information only, never adopted.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
VERSION = "adjusted-benchmark-v2"
BARS_PATH = "/v2/stocks/bars"
ADJUSTMENTS = ("raw", "split", "dividend", "split,dividend", "all")
LOCAL_MODE = {"split": "SPLIT_ADJUSTED", "dividend": "DIVIDEND_ADJUSTED", "split,dividend": "SPLIT_AND_DIVIDEND_ADJUSTED",
              "all": "FULLY_ADJUSTED"}
EVENT_TYPES = ("FORWARD_SPLIT", "REVERSE_SPLIT", "SPIN_OFF", "STOCK_DIVIDEND")
AS_OF_LIMIT = date(2026, 11, 20)
MAX_PAGES = 20


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _canon(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _dump(o: Any) -> bytes:
    return (json.dumps(o, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


# ------------------------------------------------------------------------------------------------ plan
def plan(*, ca_dirs: Sequence[Path], master_dir: Path) -> Dict[str, Any]:
    from ..universes.security_master import load_security_master_artifacts

    master = load_security_master_artifacts(str(master_dir), verify_hashes=True)
    tick = {s.instrument_id: s.current_ticker for s in master.securities.values()}
    items: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for d in ca_dirs:
        evs = json.loads((d / "normalized" / "corporate_actions_normalized.json").read_text(encoding="utf-8"))
        built = json.loads((d / "reports" / "adjustment_build_report.json").read_text(encoding="utf-8"))
        syms = set((built.get("per_symbol_summary") or built.get("symbols") or {}).keys()) or {tick[e["instrument_id"]] for e in evs}
        last_div: Dict[str, Dict[str, Any]] = {}
        for e in evs:
            sym = tick.get(e["instrument_id"])
            if sym is None or sym not in syms or not e.get("ex_date"):
                continue
            ex = date.fromisoformat(e["ex_date"])
            if ex > AS_OF_LIMIT:
                continue
            special = e["action_type"] == "CASH_DIVIDEND" and (e.get("is_special") or False)
            if e["action_type"] in EVENT_TYPES or special:
                items[sym].append({"ca_dir": d.as_posix(), "event_ids": [e["action_id"]], "types": [e["action_type"]],
                                   "ex": ex, "label": f"{e['action_type']} {e['ex_date']}"})
            elif e["action_type"] == "CASH_DIVIDEND":
                if sym not in last_div or ex > last_div[sym]["ex"]:
                    last_div[sym] = {"ca_dir": d.as_posix(), "event_ids": [e["action_id"]], "types": ["CASH_DIVIDEND"],
                                     "ex": ex, "label": f"latest ordinary dividend {e['ex_date']}"}
        for sym, it in last_div.items():
            items[sym].append(it)
    out: List[Dict[str, Any]] = []
    for sym, its in sorted(items.items()):
        its.sort(key=lambda x: x["ex"])
        merged: List[Dict[str, Any]] = []
        for it in its:
            s0, s1 = it["ex"] - timedelta(days=5), it["ex"] + timedelta(days=3)
            if merged and s0 <= merged[-1]["end"]:
                m = merged[-1]
                m["end"] = max(m["end"], s1)
                m["event_ids"] += it["event_ids"]
                m["types"] += it["types"]
                m["labels"].append(it["label"])
                m["ex_dates"].append(it["ex"].isoformat())
            else:
                merged.append({"start": s0, "end": s1, "ca_dir": it["ca_dir"], "event_ids": list(it["event_ids"]),
                               "types": list(it["types"]), "labels": [it["label"]], "ex_dates": [it["ex"].isoformat()]})
        for m in merged:
            out.append({"item_id": f"{sym}_{m['start'].isoformat()}_{m['end'].isoformat()}", "symbol": sym,
                        "start_utc": datetime.combine(m["start"], datetime.min.time(), UTC).isoformat(),
                        "end_utc": datetime.combine(m["end"], datetime.min.time(), UTC).isoformat(),
                        **{k: m[k] for k in ("ca_dir", "event_ids", "types", "labels", "ex_dates")}})
    return {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "adjustments": list(ADJUSTMENTS),
            "master_dir": master_dir.as_posix(), "ca_dirs": [d.as_posix() for d in ca_dirs], "items": out,
            "requests_estimate": len(out) * len(ADJUSTMENTS)}


# ------------------------------------------------------------------------------------------------ archive
def _params(it: Mapping[str, Any], adj: str, token: Optional[str]) -> Dict[str, Any]:
    p = {"symbols": it["symbol"], "timeframe": "5Min", "start": it["start_utc"].replace("+00:00", "Z"),
         "end": it["end_utc"].replace("+00:00", "Z"), "adjustment": adj, "feed": "sip", "limit": 10000, "sort": "asc"}
    if token:
        p["page_token"] = token
    return p


def _fp(it: Mapping[str, Any], adj: str, host: str) -> str:
    return _sha(_canon({"version": VERSION, "endpoint": BARS_PATH, "host": host, **_params(it, adj, None)}))


def _paths(d: Path, it: Mapping[str, Any], adj: str) -> Tuple[Path, Path]:
    n = f"{it['item_id']}__{adj.replace(',', '+')}"
    return d / f"{n}.meta.json", d / f"{n}.json.gz"


def verify_archive(d: Path, it: Mapping[str, Any], adj: str, host: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    mp, gp = _paths(d, it, adj)
    if not mp.is_file() or not gp.is_file():
        return None, "NO_ARCHIVE"
    meta = json.loads(mp.read_text(encoding="utf-8"))
    gz = gp.read_bytes()
    if _sha(gz) != meta.get("raw_gz_sha256"):
        return None, "GZ_HASH_MISMATCH"
    raw = gzip.decompress(gz)
    if _sha(raw) != meta.get("raw_payload_sha256"):
        return None, "PAYLOAD_HASH_MISMATCH"
    if meta.get("query_fingerprint") != _fp(it, adj, host or str(meta.get("provider_host"))):
        return None, "QUERY_FINGERPRINT_MISMATCH"
    payload = json.loads(raw)
    if any(_sha(_canon(p["body"])) != p["body_sha256"] for p in payload["pages"]):
        return None, "PAGE_HASH_MISMATCH"
    return payload, "OK"


def fetch(*, plan_obj: Mapping[str, Any], out_dir: Path, client: Any, host: str, log: Any = print) -> Dict[str, Any]:
    d = out_dir / "alpaca_bars"
    d.mkdir(parents=True, exist_ok=True)
    status, requests = [], 0
    for n, it in enumerate(plan_obj["items"], 1):
        for adj in plan_obj["adjustments"]:
            rec = {"item": it["item_id"], "adjustment": adj}
            try:
                payload, why = verify_archive(d, it, adj, host)
                if payload is not None:
                    rec["state"] = "REUSED_VERIFIED" if payload["pagination_complete"] else "INCOMPLETE_PAGINATION"
                else:
                    pages, token, seen, complete, err = [], None, set(), False, None
                    while len(pages) < MAX_PAGES:
                        resp = client.request("data", BARS_PATH, params=_params(it, adj, token))
                        body = resp.body
                        hdr = {str(k).lower(): v for k, v in (resp.headers or {}).items()}
                        pages.append({"page_index": len(pages), "params": _params(it, adj, token), "status": int(resp.status_code),
                                      "request_id": hdr.get("x-request-id"), "body": body, "body_sha256": _sha(_canon(body)),
                                      "retrieved_at_utc": datetime.now(UTC).isoformat()})
                        requests += 1
                        if not isinstance(body, dict) or "bars" not in body:
                            err = "MALFORMED_BARS_BODY"
                            break
                        token = body.get("next_page_token")
                        if not token:
                            complete = True
                            break
                        if token in seen:
                            err = "REPEATED_PAGE_TOKEN"
                            break
                        seen.add(token)
                    payload = {"version": VERSION, "item": it, "adjustment": adj, "pages": pages,
                               "pagination_complete": complete, "error": err}
                    raw = _canon(payload)
                    gz = gzip.compress(raw, mtime=0)
                    mp, gp = _paths(d, it, adj)
                    gp.write_bytes(gz)
                    mp.write_bytes(_dump({"version": VERSION, "query_fingerprint": _fp(it, adj, host), "provider_host": host,
                                          "raw_gz_sha256": _sha(gz), "raw_payload_sha256": _sha(raw),
                                          "request_ids": [p["request_id"] for p in pages], "pages": len(pages),
                                          "rejected_previous_evidence": None if why == "NO_ARCHIVE" else why}))
                    rec["state"] = "ARCHIVED_THIS_RUN" if complete else "INCOMPLETE_PAGINATION"
            except Exception as exc:  # noqa: BLE001 - isolate, record, continue
                rec.update(state="FAILED", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            status.append(rec)
        if n % 20 == 0:
            log(f"[adj-benchmark] {n}/{len(plan_obj['items'])} windows; requests_this_run={requests}")
    unresolved = [f"{s['item']}|{s['adjustment']}" for s in status if s["state"] not in ("REUSED_VERIFIED", "ARCHIVED_THIS_RUN")]
    summ = {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "requests_made_this_run": requests,
            "state_counts": dict(Counter(s["state"] for s in status)), "unresolved": unresolved, "status": status}
    (out_dir / "reports").mkdir(parents=True, exist_ok=True)
    (out_dir / "reports" / f"fetch_status.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json").write_bytes(_dump(summ))
    return summ


# ------------------------------------------------------------------------------------------------ compare
def _read_manifest_rows(man_path: Path) -> Dict[datetime, Decimal]:
    import pyarrow.parquet as pq

    man = json.loads(man_path.read_text(encoding="utf-8"))
    out: Dict[datetime, Decimal] = {}
    for fp in man["file_paths"]:
        if _sha(Path(fp).read_bytes()) != man["file_sha256s"][fp]:
            raise ValueError(f"{man_path}: parquet hash mismatch")
        for r in pq.read_table(fp, columns=["timestamp_start_utc", "close"]).to_pylist():
            out[r["timestamp_start_utc"].astimezone(UTC)] = Decimal(str(r["close"]))
    return out


def compare(*, plan_obj: Mapping[str, Any], out_dir: Path, raw_manifests: Mapping[str, Sequence[str]]) -> Dict[str, Any]:
    d = out_dir / "alpaca_bars"
    cases: List[Dict[str, Any]] = []
    raw_cache: Dict[str, Dict[datetime, Decimal]] = {}
    for it in plan_obj["items"]:
        sym = it["symbol"]
        s0, s1 = datetime.fromisoformat(it["start_utc"]), datetime.fromisoformat(it["end_utc"])
        if sym not in raw_cache:
            raw_cache.clear()
            raw_cache[sym] = {}
            for m in raw_manifests[sym]:
                raw_cache[sym].update(_read_manifest_rows(Path(m)))
        ex_ts = [datetime.combine(date.fromisoformat(x), datetime.min.time(), UTC) + timedelta(hours=13) for x in it["ex_dates"]]
        case: Dict[str, Any] = {"item": it["item_id"], "symbol": sym, "labels": it["labels"], "comparisons": {}}
        for adj in plan_obj["adjustments"]:
            payload, why = verify_archive(d, it, adj, None)
            if payload is None or not payload["pagination_complete"]:
                case["comparisons"][adj] = {"verdict": "NO_VERIFIED_ALPACA_ARCHIVE", "detail": why}
                continue
            alp = {}
            for p in payload["pages"]:
                for b in (p["body"].get("bars") or {}).get(sym, []) or []:
                    alp[datetime.fromisoformat(b["t"].replace("Z", "+00:00"))] = Decimal(str(b["c"]))
            if adj == "raw":
                loc = {t: v for t, v in raw_cache[sym].items() if s0 <= t < s1}
            else:
                mp = Path(it["ca_dir"]) / "research" / "manifests" / f"v2_{sym.lower()}_{LOCAL_MODE[adj].lower()}_res_5m" / "v1.json"
                if not mp.is_file():
                    case["comparisons"][adj] = {"verdict": "LOCAL_NOT_BUILT", "detail": f"{mp.name} absent (mode blocked)"}
                    continue
                loc = {t: v for t, v in _read_manifest_rows(mp).items() if s0 <= t < s1}
            shared = sorted(set(loc) & set(alp))
            if not shared:
                case["comparisons"][adj] = {"verdict": "NO_SHARED_BARS", "alpaca": len(alp), "local": len(loc)}
                continue
            bps = [abs(loc[t] - alp[t]) / alp[t] * 10000 for t in shared if alp[t] > 0]
            ratio = {t: loc[t] / alp[t] for t in shared if alp[t] > 0}
            steps = []
            for e in ex_ts:
                before = [ratio[t] for t in shared if t < e and t in ratio]
                after = [ratio[t] for t in shared if t >= e and t in ratio]
                if before and after:
                    steps.append(float(abs(after[0] - before[-1]) / before[-1] * 10000))
            span = (max(ratio.values()) - min(ratio.values())) / min(ratio.values()) * 10000
            case["comparisons"][adj] = {"alpaca": len(alp), "local": len(loc), "matched": len(shared),
                                        "max_abs_close_bps": round(float(max(bps)), 4), "mean_abs_close_bps": round(float(sum(bps) / len(bps)), 4),
                                        "ratio_span_bps": round(float(span), 4), "event_step_bps": [round(x, 4) for x in steps],
                                        "only_alpaca": len(set(alp) - set(loc)), "only_local": len(set(loc) - set(alp))}
        cases.append(case)
    return {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "windows": len(cases), "cases": cases}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="canonical-v2 adjusted series vs Alpaca adjusted bars")
    ap.add_argument("stage", choices=("plan", "fetch", "compare"))
    ap.add_argument("--ca-dir", action="append", default=[])
    ap.add_argument("--master-dir", default="local_market_data/phase1_closure_v1/security_master_v4_1/equity_master")
    ap.add_argument("--output-dir", default="local_market_data/phase1_ca_v2/adjusted_benchmark_v2")
    ap.add_argument("--canonical-root", action="append", default=[])
    ap.add_argument("--rps", type=float, default=3.0)
    ap.add_argument("--dotenv", default=".env")
    a = ap.parse_args(argv)
    out = Path(a.output_dir)
    pf = out / "benchmark_plan.json"
    if a.stage == "plan":
        if pf.exists():
            raise FileExistsError(f"{pf} exists (plans are never overwritten)")
        p = plan(ca_dirs=[Path(x) for x in a.ca_dir], master_dir=Path(a.master_dir))
        out.mkdir(parents=True, exist_ok=True)
        pf.write_bytes(_dump(p))
        print(json.dumps({"windows": len(p["items"]), "requests_estimate": p["requests_estimate"]}, indent=2))
        return 0
    p = json.loads(pf.read_text(encoding="utf-8"))
    if a.stage == "compare":
        from .b2_2_reclassify import no_network
        from .cohort_corporate_actions import v2_manifests_by_symbol

        with no_network():
            r = compare(plan_obj=p, out_dir=out, raw_manifests=v2_manifests_by_symbol([Path(x) for x in a.canonical_root]))
        res_dir = out / "comparison"
        res_dir.mkdir(exist_ok=True)
        (res_dir / f"comparison.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json").write_bytes(_dump(r))
        print(json.dumps({"windows": r["windows"]}, indent=2))
        return 0
    from .final55_gaps import _Throttled
    from .pilot_sip import _load_dotenv
    from .runner import build_default_alpaca_client

    _load_dotenv(a.dotenv)
    c = build_default_alpaca_client()
    if c is None:
        raise RuntimeError("Alpaca credentials missing (.env ALPACA_KEY_ID / ALPACA_SECRET_KEY)")
    tc = _Throttled(c, a.rps)
    s = fetch(plan_obj=p, out_dir=out, client=tc, host=tc.data_base_url, log=lambda m: print(m, flush=True))
    print(json.dumps({k: v for k, v in s.items() if k != "status"}, indent=2))
    return 0 if not s["unresolved"] else 3


if __name__ == "__main__":
    sys.exit(main())
