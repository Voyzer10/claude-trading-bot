"""Phase 1 decision 4: raw-only, resumable Alpaca corporate-actions collector for an explicit cohort manifest.

GET {data host}/v1/corporate-actions for the exact symbols of a cohort manifest, every page archived verbatim
(gzip of canonical JSON) with request parameters, request id, status, retrieval time and SHA-256; a checkpoint after
every page; repeated page tokens and a page cap leave the fetch INCOMPLETE. Records of unknown groups or with missing
required fields are listed separately, never dropped.

Raw only: nothing here maps events to instrument ids, normalizes them, adjusts prices or builds PIT data (those wait
for verified security identity).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

UTC = timezone.utc
COLLECTOR_VERSION = "ca-raw-collector-v1"
ENDPOINT = "/v1/corporate-actions"
DEFAULT_START = "2019-11-01"        # pre-roll: process dates of boundary events (ex-date ~2020-01) can precede them
DEFAULT_END = "2026-12-31"          # post-roll past 2026-11-27 for late-processed events
REQUIRED_FIELDS: Dict[str, Sequence[str]] = {
    "forward_splits": ("symbol", "new_rate", "old_rate", "ex_date"),
    "reverse_splits": ("symbol", "new_rate", "old_rate", "ex_date"),
    "unit_splits": ("old_symbol", "new_symbol", "effective_date"),
    "cash_dividends": ("symbol", "rate", "ex_date"),
    "stock_dividends": ("symbol", "rate", "ex_date"),
    "spin_offs": ("source_symbol", "new_symbol", "ex_date"),
    "cash_mergers": ("acquiree_symbol", "effective_date"),
    "stock_mergers": ("acquiree_symbol", "acquirer_symbol", "effective_date"),
    "stock_and_cash_mergers": ("acquiree_symbol", "acquirer_symbol", "effective_date"),
    "redemptions": ("symbol", "process_date"),
    "name_changes": ("old_symbol", "new_symbol", "process_date"),
    "worthless_removals": ("symbol", "process_date"),
    "rights_distributions": ("source_symbol", "new_symbol", "ex_date"),
}


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def load_cohort_manifest(path: Path) -> Dict[str, Any]:
    m = json.loads(path.read_text(encoding="utf-8"))
    syms = [str(s).strip().upper() for s in m["symbols"]]
    if len(set(syms)) != len(syms) or not syms:
        raise ValueError(f"{path}: empty or duplicate symbols")
    return {"cohort_id": m.get("cohort_id"), "symbols": syms, "manifest_path": path.as_posix(),
            "manifest_sha256": _sha(path.read_bytes())}


def request_fingerprint(params: Mapping[str, Any]) -> str:
    return _sha(_canon({"collector": COLLECTOR_VERSION, "endpoint": ENDPOINT, **params}))


def audit_records(pages: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Counts per group, records of unknown groups and records missing required fields (kept, listed)."""
    counts: Dict[str, int] = {}
    unknown: List[Dict[str, Any]] = []
    incomplete: List[Dict[str, Any]] = []
    for pg in pages:
        groups = (pg["body"].get("corporate_actions") or {})
        for g, recs in groups.items():
            counts[g] = counts.get(g, 0) + len(recs or [])
            for r in recs or []:
                ref = {"group": g, "page_index": pg["page_index"], "record": r}
                if g not in REQUIRED_FIELDS:
                    unknown.append(ref)
                    continue
                miss = [f for f in REQUIRED_FIELDS[g] if r.get(f) in (None, "")]
                if miss:
                    incomplete.append({**ref, "missing_fields": miss})
    return {"counts_by_group": dict(sorted(counts.items())), "total_records": sum(counts.values()),
            "unknown_group_records": unknown, "incomplete_records": incomplete}


class CorporateActionsRawCollector:
    def __init__(self, *, client: Any, output_dir: Path, log: Optional[Callable[[str], None]] = None) -> None:
        self.client, self.out, self.log = client, Path(output_dir), log
        if any(p.lower().startswith("pilot_sip_") for p in self.out.resolve().parts):
            raise ValueError("refusing to write inside a pilot_sip_* directory")
        self.pages_dir = self.out / "pages"
        self.ckpt = self.out / "checkpoint.json"
        self.meta = self.out / "fetch_meta.json"

    def _verify_pages(self, recorded: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        pages = []
        for r in recorded:
            gz = (self.pages_dir / r["file"]).read_bytes()
            if _sha(gz) != r["gz_sha256"]:
                raise RuntimeError(f"archived page {r['file']} gz hash mismatch: refusing to resume")
            pg = json.loads(gzip.decompress(gz))
            if _sha(_canon(pg["body"])) != r["body_sha256"]:
                raise RuntimeError(f"archived page {r['file']} body hash mismatch: refusing to resume")
            pages.append(pg)
        return pages

    def fetch(self, *, symbols: Sequence[str], start: str = DEFAULT_START, end: str = DEFAULT_END,
              data_quality: Optional[str] = "all", cusips: Sequence[str] = (), limit: int = 1000, max_pages: int = 500,
              manifest_info: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"start": start, "end": end, "limit": int(limit), "sort": "asc"}
        if symbols:
            params["symbols"] = ",".join(symbols)
        if cusips:
            params["cusips"] = ",".join(cusips)
        if data_quality:
            params["data_quality"] = data_quality
        fp = request_fingerprint(params)
        self.out.mkdir(parents=True, exist_ok=True)
        self.pages_dir.mkdir(exist_ok=True)
        if self.meta.is_file():
            done = json.loads(self.meta.read_text(encoding="utf-8"))
            if done.get("request_fingerprint") != fp:
                raise RuntimeError("output dir holds a completed fetch with a different request fingerprint")
            self._verify_pages(done["pages"])
            return {**done, "resumed": True, "requests_made_this_run": 0}
        state = {"request_fingerprint": fp, "pages": [], "seen_tokens": [], "next_page_token": None}
        if self.ckpt.is_file():
            state = json.loads(self.ckpt.read_text(encoding="utf-8"))
            if state.get("request_fingerprint") != fp:
                raise RuntimeError("checkpoint belongs to a different request; use a new output directory")
            self._verify_pages(state["pages"])
        made, status = 0, "INCOMPLETE"
        while True:
            if len(state["pages"]) >= max_pages:
                status = f"INCOMPLETE_MAX_PAGES_{max_pages}"
                break
            q = dict(params)
            if state["next_page_token"]:
                q["page_token"] = state["next_page_token"]
            resp = self.client.request("data", ENDPOINT, method="GET", params=q)
            made += 1
            if int(resp.status_code) != 200 or not isinstance(resp.body, dict):
                raise RuntimeError(f"HTTP {resp.status_code} on {ENDPOINT}; nothing marked complete (resume later)")
            hdr = {str(k).lower(): v for k, v in (resp.headers or {}).items()}
            i = len(state["pages"])
            page = {"page_index": i, "request_params": q, "response_status": int(resp.status_code),
                    "request_id": hdr.get("x-request-id"), "retrieved_at_utc": datetime.now(UTC).isoformat(),
                    "rate_limit": {k: v for k, v in hdr.items() if k.startswith("x-ratelimit")}, "body": resp.body}
            gz = gzip.compress(_canon(page), mtime=0)
            name = f"page_{i:04d}.json.gz"
            _atomic(self.pages_dir / name, gz)
            nxt = resp.body.get("next_page_token")
            state["pages"].append({"file": name, "gz_sha256": _sha(gz), "body_sha256": _sha(_canon(resp.body)),
                                   "request_id": page["request_id"], "retrieved_at_utc": page["retrieved_at_utc"],
                                   "next_page_token": nxt})
            if self.log:
                self.log(f"[ca-raw] page {i} records={sum(len(v or []) for v in (resp.body.get('corporate_actions') or {}).values())} "
                         f"next={'yes' if nxt else 'no'} request_id={page['request_id']}")
            if nxt and nxt in state["seen_tokens"]:
                status = "INCOMPLETE_REPEATED_PAGE_TOKEN"
                _atomic(self.ckpt, _canon(state))
                break
            state["next_page_token"] = nxt
            if nxt:
                state["seen_tokens"].append(nxt)
            _atomic(self.ckpt, _canon(state))
            if not nxt:
                status = "COMPLETE"
                break
        pages = self._verify_pages(state["pages"])
        meta = {"collector_version": COLLECTOR_VERSION, "endpoint": ENDPOINT, "provider_host": str(getattr(self.client, "data_base_url", "")),
                "request_params": params, "request_fingerprint": fp, "status": status, "pages": state["pages"],
                "cohort_manifest": dict(manifest_info or {}), "symbols": list(symbols), "cusips": list(cusips),
                "completed_at_utc": datetime.now(UTC).isoformat(), "requests_made_this_run": made,
                "scope_note": "RAW ONLY: no instrument mapping, normalization, adjustment or PIT output.",
                **audit_records(pages)}
        if status == "COMPLETE":
            _atomic(self.meta, (json.dumps(meta, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))
        else:
            _atomic(self.out / "fetch_incomplete.json", (json.dumps(meta, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))
        return meta


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Raw Alpaca corporate-actions collector (resumable, foreground)")
    ap.add_argument("--cohort-manifest", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--end", default=DEFAULT_END)
    ap.add_argument("--data-quality", default="all", help="'all' as approved; pass '' to omit the parameter")
    ap.add_argument("--cusips", nargs="*", default=[], help="supplemental query by verified historical CUSIPs")
    ap.add_argument("--dotenv", default=".env")
    a = ap.parse_args(argv)
    from .pilot_sip import _load_dotenv
    from .runner import build_default_alpaca_client

    man = load_cohort_manifest(Path(a.cohort_manifest))
    _load_dotenv(a.dotenv)
    client = build_default_alpaca_client()
    if client is None:
        raise SystemExit("Alpaca credentials missing")
    res = CorporateActionsRawCollector(client=client, output_dir=Path(a.output_dir), log=print).fetch(
        symbols=man["symbols"], start=a.start, end=a.end, data_quality=a.data_quality or None, cusips=a.cusips,
        manifest_info=man)
    print(json.dumps({k: res[k] for k in ("status", "total_records", "counts_by_group", "requests_made_this_run")}, indent=2))
    print(f"unknown-group records: {len(res['unknown_group_records'])}; incomplete records: {len(res['incomplete_records'])}")
    return 0 if res["status"] == "COMPLETE" else 2


if __name__ == "__main__":
    raise SystemExit(main())
