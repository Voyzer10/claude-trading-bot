"""Phase 1 Stage B (D1): full-window SIP trade evidence for missing 5m bars.

Per contiguous missing interval of <= ``full_window_max_bars`` bars, ONE /v2/stocks/trades query covers the whole
interval plus ``CONTEXT_BARS`` present bars on each side (so no bar is classified from another bar's sampled slice);
longer intervals keep the legacy three 5-minute probe slices unless the regular-session bounds of the trading day are
given (B2.2 / D4), in which case ONE ``FULL_SESSION`` window covers the whole regular session. For every window:

* every page is followed until ``next_page_token`` is exhausted; a repeated token, a malformed body, an error or
  hitting ``max_pages`` leaves the window INCOMPLETE, and incomplete evidence never supports a classification;
* raw page bodies are archived (gzip, canonical JSON) with per-page SHA-256, request parameters, tokens, status,
  request id and retrieval time;
* trades are normalised to integer nanoseconds and filtered locally with the half-open window ``[start, end)``;
  duplicates across pages (same time / exchange / trade id) are counted once; same key with different content is a
  conflict and makes the window unusable;
* per missing bar, trades inside ``[bar, bar + 5m)`` are summarised with gap_recovery's SIP OHLC-eligibility rules
  (``NON_OHLC_UPDATE_TRADE_CONDITIONS``);
* the rules are validated against the provider's own bar construction on the present context bars: a present bar
  must contain >= 1 eligible trade and its high / low must equal the eligible trades' max / min price. With a
  ``session_of`` classifier (B2.2 / D3) only REGULAR-session context bars are used; pre- and post-market bars are
  recorded as excluded (timestamp + session) and never count as validation. Without at least one consistent context
  bar, or with any inconsistent one, ``eligibility_rules_validated`` is False and a VERIFIED_NO_TRADE cannot be issued.

Evidence is reused on resume only when the query fingerprint (version, symbol, endpoint, feed, limit, windows,
provider host), the interval fingerprint and every archived hash match; the analysis is then recomputed from the
archived pages. Anything else is rejected (reason recorded) and re-fetched.
"""
from __future__ import annotations

import bisect
import gzip
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
TRADE_EVIDENCE_VERSION = "trade-evidence-v2-full-window"
LEGACY_FULL_WINDOW_MAX_BARS = 3           # gap_recovery v1: <= 3 bars full window, else 3 slices
D1_FULL_WINDOW_MAX_BARS = 15              # approved D1 for Cohort 2
CONTEXT_BARS = 2                          # present bars queried on each side of a full window
MAX_PAGES_PER_WINDOW = 200
FULL_SESSION_MAX_PAGES = 2000             # a whole regular session can need many 10k-trade pages
CONTEXT_POLICY_REGULAR_ONLY = "REGULAR_ONLY"
CONTEXT_POLICY_ALL = "ALL_PRESENT_BARS"   # D1 behaviour when no session classifier is given
# OHLC-eligibility semantics. v1: SIP condition codes only (all evidence and artifacts up to B2.4).
# v2 (approved B2.6): additionally, prints whose update status ``u`` is canceled / incorrect are not eligible.
ELIGIBILITY_SEMANTICS_V1 = "eligibility-v1-conditions"
ELIGIBILITY_SEMANTICS_V2 = "eligibility-v2-conditions-cancel-aware"
ELIGIBILITY_SEMANTICS = (ELIGIBILITY_SEMANTICS_V1, ELIGIBILITY_SEMANTICS_V2)
PAGE_LIMIT = 10000
TRADES_PATH = "/v2/stocks/trades"
BAR = timedelta(minutes=5)
_NS = 1_000_000_000


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _dt_ns(dt: datetime) -> int:
    dt = dt.astimezone(UTC)
    return (int(dt.replace(microsecond=0).timestamp()) * _NS) + dt.microsecond * 1000


def parse_trade_ts_ns(value: Any) -> int:
    """RFC 3339 timestamp (any fractional precision, 'Z' or offset) -> exact integer nanoseconds since the epoch."""
    s = str(value).strip()
    if s.endswith("Z"):
        s, off = s[:-1], "+00:00"
    elif len(s) > 6 and s[-6] in "+-" and s[-3] == ":":
        s, off = s[:-6], s[-6:]
    else:
        raise ValueError(f"trade timestamp without timezone: {value!r}")
    frac_ns = 0
    if "." in s:
        s, frac = s.split(".", 1)
        if not frac.isdigit() or len(frac) > 9:
            raise ValueError(f"bad fractional seconds in {value!r}")
        frac_ns = int(frac.ljust(9, "0"))
    base = datetime.fromisoformat(s + off)
    return int(base.timestamp()) * _NS + frac_ns


def plan_trade_windows(interval: Mapping[str, Any], full_window_max_bars: int, *,
                       session_bounds: Optional[Tuple[datetime, datetime]] = None) -> List[Dict[str, Any]]:
    """The windows to query for one contiguous missing interval (half-open, UTC). ``session_bounds``: the regular
    session ``[open, close)`` of the interval's trading day; with it, an interval longer than ``full_window_max_bars``
    gets one FULL_SESSION window instead of three slices."""
    ts = [datetime.fromisoformat(t).astimezone(UTC) for t in interval["timestamps_utc"]]
    if not ts or any(b - a != BAR for a, b in zip(ts, ts[1:])):
        raise ValueError(f"interval {interval.get('interval_id')} is not a contiguous 5m run")
    if len(ts) > full_window_max_bars and session_bounds is not None:
        s0, s1 = (session_bounds[0].astimezone(UTC), session_bounds[1].astimezone(UTC))
        if not (s0 <= ts[0] and ts[-1] + BAR <= s1):
            raise ValueError(f"interval {interval.get('interval_id')} is not inside the regular session {s0}..{s1}")
        return [{"kind": "FULL_SESSION", "start": s0, "end": s1, "covers": [t.isoformat() for t in ts]}]
    if len(ts) <= full_window_max_bars:
        pad = BAR * CONTEXT_BARS
        return [{"kind": "FULL_WINDOW", "start": ts[0] - pad, "end": ts[-1] + BAR + pad,
                 "covers": [t.isoformat() for t in ts]}]
    sel = [ts[0], ts[len(ts) // 2], ts[-1]]
    return [{"kind": "SLICE", "start": t, "end": t + BAR, "covers": [t.isoformat()]} for t in sel]


def query_fingerprint(*, symbol: str, windows: Sequence[Mapping[str, Any]], provider_host: str) -> str:
    return _sha(_canon({
        "version": TRADE_EVIDENCE_VERSION, "symbol": symbol, "endpoint": TRADES_PATH, "feed": "sip",
        "limit": PAGE_LIMIT, "provider_host": provider_host,
        "windows": [{"kind": w["kind"], "start": w["start"].isoformat(), "end": w["end"].isoformat()} for w in windows],
    }))


def interval_fingerprint(interval: Mapping[str, Any]) -> str:
    return _sha(_canon({"symbol": interval["symbol"], "timestamps_utc": list(interval["timestamps_utc"])}))


def fetch_window_pages(client: Any, *, symbol: str, start: datetime, end: datetime,
                       max_pages: int = MAX_PAGES_PER_WINDOW) -> Dict[str, Any]:
    """Every page of one trades window. Client errors propagate (the run stops; nothing is checkpointed)."""
    pages: List[Dict[str, Any]] = []
    token: Optional[str] = None
    seen_tokens: set = set()
    while True:
        params: Dict[str, Any] = {"symbols": symbol, "start": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                                  "end": end.astimezone(UTC).isoformat().replace("+00:00", "Z"), "feed": "sip",
                                  "limit": PAGE_LIMIT}
        if token:
            params["page_token"] = token
        resp = client.request("data", TRADES_PATH, params=params)
        body = resp.body
        headers = {str(k).lower(): v for k, v in (resp.headers or {}).items()}
        page = {"page_index": len(pages), "request_params": params, "response_status": int(resp.status_code),
                "request_id": headers.get("x-request-id"), "retrieved_at_utc": datetime.now(UTC).isoformat(),
                "body": body, "body_sha256": _sha(_canon(body))}
        pages.append(page)
        if not isinstance(body, dict) or "trades" not in body or not isinstance(body.get("trades") or {}, dict):
            return {"pages": pages, "pagination_complete": False, "error": "MALFORMED_TRADES_BODY"}
        nxt = body.get("next_page_token")
        if not nxt:
            return {"pages": pages, "pagination_complete": True, "error": None}
        if nxt in seen_tokens:
            return {"pages": pages, "pagination_complete": False, "error": "REPEATED_PAGE_TOKEN"}
        if len(pages) >= max_pages:
            return {"pages": pages, "pagination_complete": False, "error": f"MAX_PAGES_{max_pages}_REACHED"}
        seen_tokens.add(nxt)
        token = str(nxt)


def _dec(x: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None


def _trade_rows(window: Mapping[str, Any], symbol: str) -> Tuple[List[Dict[str, Any]], int, int, int]:
    """(unique trades in [start, end) with 'ns' added, duplicates, conflicts, outside-window) for one window."""
    s_ns, e_ns = _dt_ns(window["start"]), _dt_ns(window["end"])
    by_key: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    dups = conflicts = outside = 0
    for pg in window["pages"]:
        for tr in ((pg.get("body") or {}).get("trades") or {}).get(symbol) or []:
            ns = parse_trade_ts_ns(tr["t"])
            if not (s_ns <= ns < e_ns):
                outside += 1
                continue
            key = (ns, str(tr.get("x")), str(tr.get("i")))
            sig = (str(tr.get("p")), str(tr.get("s")), tuple(str(c) for c in (tr.get("c") or [])), str(tr.get("z")))
            prev = by_key.get(key)
            if prev is None:
                by_key[key] = {**tr, "ns": ns, "_sig": sig}
            elif prev["_sig"] == sig:
                dups += 1
            else:
                conflicts += 1
    rows = sorted(by_key.values(), key=lambda r: (r["ns"], str(r.get("x")), str(r.get("i"))))
    for r in rows:
        r.pop("_sig", None)
    return rows, dups, conflicts, outside


def _eligible(tr: Mapping[str, Any], semantics: str = ELIGIBILITY_SEMANTICS_V1) -> bool:
    from .gap_recovery import NON_OHLC_UPDATE_TRADE_CONDITIONS, WITHDRAWN_TRADE_UPDATE_STATUSES

    if semantics not in ELIGIBILITY_SEMANTICS:
        raise ValueError(f"unknown eligibility semantics {semantics!r}")
    conds = [str(c).strip() for c in (tr.get("c") or []) if str(c).strip()]
    if any(c in NON_OHLC_UPDATE_TRADE_CONDITIONS for c in conds):
        return False
    return not (semantics == ELIGIBILITY_SEMANTICS_V2 and str(tr.get("u") or "") in WITHDRAWN_TRADE_UPDATE_STATUSES)


def eligibility_predicate(semantics: str) -> Callable[[Mapping[str, Any]], bool]:
    return lambda tr: _eligible(tr, semantics)


def _rows_between(ns_list: Sequence[int], rows: Sequence[Dict[str, Any]], b0: int, b1: int) -> List[Dict[str, Any]]:
    return list(rows[bisect.bisect_left(ns_list, b0):bisect.bisect_left(ns_list, b1)])


def analyze_evidence(interval: Mapping[str, Any], windows: Sequence[Mapping[str, Any]],
                     context_bars: Mapping[str, Mapping[str, Any]], *,
                     session_of: Optional[Callable[[datetime], str]] = None,
                     eligibility_semantics: str = ELIGIBILITY_SEMANTICS_V1) -> Dict[str, Any]:
    """Deterministic analysis of fetched (or archived) windows. ``context_bars``: present bars (UTC ISO start ->
    {'high', 'low'}) from the stored canonical data, used to validate the eligibility rules. ``session_of``: session
    classifier (calendar); when given, only REGULAR-session context bars validate the rules (B2.2 / D3)."""
    from .gap_recovery import _analyze_sip_trades

    if eligibility_semantics not in ELIGIBILITY_SEMANTICS:
        raise ValueError(f"unknown eligibility semantics {eligibility_semantics!r}")
    cancel_aware = eligibility_semantics == ELIGIBILITY_SEMANTICS_V2
    sym = interval["symbol"]
    missing = set(interval["timestamps_utc"])
    per_bar: Dict[str, Dict[str, Any]] = {}
    win_meta: List[Dict[str, Any]] = []
    validation: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    all_rows: List[Dict[str, Any]] = []
    all_complete = True
    for w in windows:
        rows, dups, conflicts, outside = _trade_rows(w, sym)
        ns_list = [r["ns"] for r in rows]
        complete = bool(w["pagination_complete"]) and conflicts == 0
        all_complete = all_complete and complete
        all_rows.extend(rows)
        win_meta.append({"kind": w["kind"], "start_utc": w["start"].isoformat(), "end_utc": w["end"].isoformat(),
                         "pages_fetched": len(w["pages"]), "pagination_complete": bool(w["pagination_complete"]),
                         "error": w.get("error"), "page_sha256s": [p["body_sha256"] for p in w["pages"]],
                         "trades_in_window": len(rows), "duplicate_trades_removed": dups,
                         "conflicting_trade_keys": conflicts, "trades_outside_half_open_window": outside,
                         "usable": complete})
        # eligibility rules vs the provider's present bars inside this window
        t = w["start"]
        while t < w["end"]:
            iso = t.isoformat()
            bar = context_bars.get(iso)
            if bar is not None and iso not in missing:
                sess = session_of(t) if session_of is not None else None
                if sess is not None and sess != "REGULAR":
                    excluded.append({"bar_utc": iso, "session": sess})
                else:
                    b0, b1 = _dt_ns(t), _dt_ns(t + BAR)
                    elig = [_dec(r.get("p")) for r in _rows_between(ns_list, rows, b0, b1)
                            if _eligible(r, eligibility_semantics)]
                    elig = [p for p in elig if p is not None]
                    hi, lo = _dec(bar["high"]), _dec(bar["low"])
                    ok = bool(elig) and max(elig) == hi and min(elig) == lo
                    validation.append({"bar_utc": iso, "session": sess, "eligible_trades": len(elig),
                                       "bar_high": str(hi), "bar_low": str(lo),
                                       "eligible_max": str(max(elig)) if elig else None,
                                       "eligible_min": str(min(elig)) if elig else None, "consistent": ok})
            t += BAR
        for iso in w["covers"]:
            b0 = parse_trade_ts_ns(iso.replace("+00:00", "Z"))
            in_bar = _rows_between(ns_list, rows, b0, b0 + 300 * _NS)
            per_bar[iso] = {**_analyze_sip_trades(in_bar, cancel_aware=cancel_aware),
                            "eligibility_semantics": eligibility_semantics,
                            "probe_windows": [{"probe_start_utc": iso, "trades_count": len(in_bar),
                                               "pagination_complete": complete, "window_kind": w["kind"]}],
                            "covered_by_own_window": True}
    n_ok = sum(1 for v in validation if v["consistent"])
    rules_status = ("PASSED" if validation and n_ok == len(validation)
                    else "FAILED" if any(not v["consistent"] for v in validation)
                    else "NO_REGULAR_CONTEXT" if excluded else "NO_CONTEXT_BARS")
    for v in per_bar.values():
        v["eligibility_rules_validated"] = rules_status == "PASSED"
        v["eligibility_rules_status"] = rules_status
    interval_summary = {**_analyze_sip_trades(all_rows, cancel_aware=cancel_aware),
                        "probe_windows": [{"probe_start_utc": m["start_utc"], "probe_end_utc": m["end_utc"],
                                           "trades_count": m["trades_in_window"], "pagination_complete": m["usable"],
                                           "pages_fetched": m["pages_fetched"]} for m in win_meta],
                        "eligibility_rules_validated": rules_status == "PASSED",
                        "eligibility_rules_status": rules_status}
    starts = {parse_trade_ts_ns(iso.replace("+00:00", "Z")) for iso in missing}
    in_missing = [r for r in all_rows if (r["ns"] // (300 * _NS)) * (300 * _NS) in starts]
    odd_lot = sum(1 for r in in_missing if "I" in [str(c).strip() for c in (r.get("c") or [])])
    return {
        "per_bar": dict(sorted(per_bar.items())),
        "interval_summary": interval_summary,
        "windows": win_meta,
        "all_windows_complete": all_complete,
        "rules_validation": {"status": rules_status, "context_bars_checked": len(validation),
                             "consistent": n_ok, "details": validation,
                             "eligibility_semantics": eligibility_semantics,
                             "context_session_policy": (CONTEXT_POLICY_REGULAR_ONLY if session_of is not None
                                                        else CONTEXT_POLICY_ALL),
                             "excluded_context_bars": excluded},
        "missing_bar_trade_conditions": {
            "trades_in_missing_bars": len(in_missing),
            "eligible": sum(1 for r in in_missing if _eligible(r, eligibility_semantics)),
            "odd_lot_I": odd_lot,
            "condition_histogram": _analyze_sip_trades(in_missing)["top_conditions"],
            "update_status_histogram": _analyze_sip_trades(in_missing, cancel_aware=True)["update_status_counts"],
        },
    }


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _verify_archive(meta_path: Path, gz_path: Path, qfp: str, ifp: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Archived pages if every fingerprint and hash matches, else (None, rejection reason)."""
    if not meta_path.is_file() or not gz_path.is_file():
        return None, "NO_ARCHIVE"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError:
        return None, "META_UNREADABLE"
    if meta.get("evidence_version") != TRADE_EVIDENCE_VERSION:
        return None, "STALE_EVIDENCE_VERSION"
    if meta.get("query_fingerprint") != qfp:
        return None, "STALE_QUERY_FINGERPRINT"
    if meta.get("interval_fingerprint") != ifp:
        return None, "STALE_INTERVAL_FINGERPRINT"
    gz = gz_path.read_bytes()
    if _sha(gz) != meta.get("raw_gz_sha256"):
        return None, "TAMPERED_GZ_SHA256"
    try:
        raw = gzip.decompress(gz)
    except OSError:
        return None, "TAMPERED_GZ_UNREADABLE"
    if _sha(raw) != meta.get("raw_payload_sha256"):
        return None, "TAMPERED_PAYLOAD_SHA256"
    payload = json.loads(raw)
    for w in payload.get("windows") or []:
        for p in w.get("pages") or []:
            if _sha(_canon(p.get("body"))) != p.get("body_sha256"):
                return None, "TAMPERED_PAGE_SHA256"
    return payload, "OK"


def collect_trade_evidence(
    *,
    client: Any,
    interval: Mapping[str, Any],
    out_dir: str,
    context_bars: Mapping[str, Mapping[str, Any]],
    full_window_max_bars: int,
    provider_host: str,
    max_pages: int = MAX_PAGES_PER_WINDOW,
    session_bounds: Optional[Tuple[datetime, datetime]] = None,
    session_of: Optional[Callable[[datetime], str]] = None,
    eligibility_semantics: str = ELIGIBILITY_SEMANTICS_V1,
) -> Dict[str, Any]:
    """Evidence for one interval: reused from a verified archive, else fetched (requires ``client``) and archived.
    ``session_bounds`` selects one FULL_SESSION window for long intervals (D4); ``session_of`` limits the rule
    validation to REGULAR-session context bars (D3)."""
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    itv_id = interval["interval_id"]
    windows = plan_trade_windows(interval, full_window_max_bars, session_bounds=session_bounds)
    qfp = query_fingerprint(symbol=interval["symbol"], windows=windows, provider_host=provider_host)
    ifp = interval_fingerprint(interval)
    meta_path, gz_path = d / f"{itv_id}.v2.meta.json", d / f"{itv_id}.v2.json.gz"
    payload, why = _verify_archive(meta_path, gz_path, qfp, ifp)
    requests = 0
    if payload is not None:
        fetched = [{**w, "pages": pw["pages"], "pagination_complete": pw["pagination_complete"], "error": pw.get("error")}
                   for w, pw in zip(windows, payload["windows"])]
        reused, rejected = True, None
    else:
        if client is None:
            raise RuntimeError(f"{itv_id}: no reusable evidence ({why}) and no client to fetch it")
        fetched = []
        for w in windows:
            res = fetch_window_pages(client, symbol=interval["symbol"], start=w["start"], end=w["end"], max_pages=max_pages)
            requests += len(res["pages"])
            fetched.append({**w, **res})
        payload = {"evidence_version": TRADE_EVIDENCE_VERSION, "interval_id": itv_id, "symbol": interval["symbol"],
                   "windows": [{"kind": w["kind"], "start_utc": w["start"].isoformat(), "end_utc": w["end"].isoformat(),
                                "pages": w["pages"], "pagination_complete": w["pagination_complete"],
                                "error": w.get("error")} for w in fetched]}
        raw = _canon(payload)
        gz = gzip.compress(raw, compresslevel=6, mtime=0)
        _atomic_write(gz_path, gz)
        reused, rejected = False, (None if why == "NO_ARCHIVE" else why)
        meta = {"evidence_version": TRADE_EVIDENCE_VERSION, "interval_id": itv_id, "symbol": interval["symbol"],
                "query_fingerprint": qfp, "interval_fingerprint": ifp, "provider_host": provider_host,
                "full_window_max_bars": full_window_max_bars, "raw_gz_path": str(gz_path).replace("\\", "/"),
                "raw_gz_sha256": _sha(gz), "raw_payload_sha256": _sha(raw), "requests_made": requests,
                "retrieved_at_utc": datetime.now(UTC).isoformat(), "rejected_previous_evidence": rejected}
        _atomic_write(meta_path, json.dumps(meta, indent=2, sort_keys=True).encode("utf-8"))   # written last
    analysis = analyze_evidence(interval, fetched, context_bars, session_of=session_of,
                                eligibility_semantics=eligibility_semantics)
    return {
        "interval_id": itv_id, "symbol": interval["symbol"], "trading_date": interval.get("trading_date"),
        "bar_count": len(interval["timestamps_utc"]), "evidence_version": TRADE_EVIDENCE_VERSION,
        "full_window_covered": all(w["kind"] in ("FULL_WINDOW", "FULL_SESSION") for w in windows),
        "window_kinds": sorted({w["kind"] for w in windows}),
        "raw_meta_path": str(meta_path).replace("\\", "/"),
        "query_fingerprint": qfp, "reused": reused, "rejected_previous_evidence": rejected, "requests_made": requests,
        "raw_gz_path": str(gz_path).replace("\\", "/"),
        **analysis["interval_summary"],
        "per_bar": analysis["per_bar"], "windows": analysis["windows"],
        "all_windows_complete": analysis["all_windows_complete"], "rules_validation": analysis["rules_validation"],
        "missing_bar_trade_conditions": analysis["missing_bar_trade_conditions"],
    }


def load_archived_trades(meta_path: Path, gz_path: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """(meta, unique in-window trades with ``ns`` / ``window_index`` / ``page_index``) of a v2 archive after its gz,
    payload and page hashes are re-verified; raises ValueError on any mismatch (never returns unverified trades)."""
    meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    gz = Path(gz_path).read_bytes()
    if _sha(gz) != meta.get("raw_gz_sha256"):
        raise ValueError(f"{gz_path}: gz SHA-256 does not match its meta")
    raw = gzip.decompress(gz)
    if _sha(raw) != meta.get("raw_payload_sha256"):
        raise ValueError(f"{gz_path}: payload SHA-256 does not match its meta")
    payload = json.loads(raw)
    if payload.get("symbol") != meta.get("symbol") or payload.get("interval_id") != meta.get("interval_id"):
        raise ValueError(f"{gz_path}: payload identity differs from its meta")
    out: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    for wi, w in enumerate(payload.get("windows") or []):
        s_ns = parse_trade_ts_ns(str(w["start_utc"]).replace("+00:00", "Z"))
        e_ns = parse_trade_ts_ns(str(w["end_utc"]).replace("+00:00", "Z"))
        for pi, pg in enumerate(w.get("pages") or []):
            if _sha(_canon(pg.get("body"))) != pg.get("body_sha256"):
                raise ValueError(f"{gz_path}: page {wi}/{pi} SHA-256 mismatch")
            for tr in ((pg.get("body") or {}).get("trades") or {}).get(payload["symbol"]) or []:
                ns = parse_trade_ts_ns(tr["t"])
                if s_ns <= ns < e_ns:
                    out.setdefault((ns, str(tr.get("x")), str(tr.get("i"))),
                                   {**tr, "ns": ns, "window_index": wi, "page_index": pi,
                                    "page_sha256": pg.get("body_sha256"), "request_id": pg.get("request_id")})
    return meta, sorted(out.values(), key=lambda r: (r["ns"], str(r.get("x")), str(r.get("i"))))


def trade_summary_for_bar(evidence: Mapping[str, Any], ts_utc_iso: str) -> Dict[str, Any]:
    """The summary a bar is classified from: its own window when it has one; otherwise (legacy 3-slice intervals)
    the interval summary, flagged as not covered by its own window."""
    own = (evidence.get("per_bar") or {}).get(ts_utc_iso)
    if own is not None:
        return dict(own)
    return {k: v for k, v in evidence.items() if k not in ("per_bar", "windows", "rules_validation")} | {
        "covered_by_own_window": False}
