"""Phase 1 Stage B2.2 / D4: one complete regular-session SIP trade query per long whole-session interval.

For every missing interval longer than the D1 full-window limit, ONE ``/v2/stocks/trades`` window covers the whole
regular session ``[open, close)`` of its trading day (early closes honoured by the verified calendar). Present
regular-session bars of that day (if any) are the context that validates the eligibility rules; pre/post-market bars
are never used. Pagination, page archiving, half-open filtering, duplicate / conflict detection, resumption and tamper
rejection are those of ``trade_evidence.collect_trade_evidence``. Every missing bar is classified from its own
5-minute slice of the session: an empty or all-ineligible interval is never applied wholesale.

Outputs go to a NEW directory (never the source evidence dir, never a pilot dataset). The run needs the network only
for intervals without a verified archive; ``--offline`` refuses to fetch at all.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..calendars.us_equity import USEquityCalendarAdapter
from . import trade_evidence as TE
from .b2_2_reclassify import (
    _context_for,
    _dump,
    classify_interval_records,
    regular_session_bounds,
)
from .gap_recovery import DEFAULT_OFFICIAL_HALT_EVENTS, MissingCandleRecord, _load_existing_canonical_by_symbol

UTC = timezone.utc
FULL_SESSION_RUN_VERSION = "b2_2-d4-full-session-v1"


class _LazyClient:
    """Builds the real Alpaca client only on the first request (so a fully-resumed run opens no connection)."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory, self._client, self.requests = factory, None, 0
        self.data_base_url = "https://data.alpaca.markets"

    def request(self, *a: Any, **k: Any) -> Any:
        if self._client is None:
            self._client = self._factory()
            self.data_base_url = str(getattr(self._client, "data_base_url", self.data_base_url))
        self.requests += 1
        return self._client.request(*a, **k)


def long_intervals(evidence_dir: Path, min_bars: int = TE.D1_FULL_WINDOW_MAX_BARS + 1) -> List[Dict[str, Any]]:
    itvs = json.loads((evidence_dir / "inventory" / "missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    return [i for i in itvs if int(i["bar_count"]) >= min_bars]


def run_full_session_retrieval(*, evidence_dir: str, source_pilot_dir: str, output_dir: str,
                               client: Optional[Any] = None, client_factory: Optional[Callable[[], Any]] = None,
                               provider_host: str = "https://data.alpaca.markets",
                               max_pages: int = TE.FULL_SESSION_MAX_PAGES, offline: bool = False,
                               interval_ids: Optional[Sequence[str]] = None,
                               log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    ev_root, out = Path(evidence_dir), Path(output_dir)
    out_te, out_rep = out / "trade_evidence", out / "reports"
    if out.resolve() == ev_root.resolve() or ev_root.resolve() in out.resolve().parents:
        raise ValueError("output_dir must be a new directory outside the source evidence dir")
    if any(part.lower().startswith("pilot_sip_") for part in out.resolve().parts):
        raise ValueError(f"refusing to write inside a pilot_sip_* directory: {out}")
    itvs = long_intervals(ev_root)
    if interval_ids is not None:
        itvs = [i for i in itvs if i["interval_id"] in set(interval_ids)]
    inv = json.loads((ev_root / "inventory" / "missing_candle_inventory.json").read_text(encoding="utf-8"))
    recs = [MissingCandleRecord(**r) for r in inv["records"]]
    cals = {x: USEquityCalendarAdapter(calendar_id=x) for x in ("XNAS", "XNYS")}
    canon, _m = _load_existing_canonical_by_symbol(Path(source_pilot_dir), sorted({i["symbol"] for i in itvs}))
    if offline:
        fetch_client: Any = None
    elif client is not None:
        fetch_client = client
    else:
        if client_factory is None:
            raise ValueError("no client and no client_factory: use offline=True to reuse archives only")
        fetch_client = _LazyClient(client_factory)
    host = str(getattr(fetch_client, "data_base_url", provider_host)) if fetch_client is not None else provider_host

    index: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []
    total_requests = 0
    for n, itv in enumerate(itvs, 1):
        cal = cals[itv["exchange"]]
        sb = regular_session_bounds(cal, itv)
        if sb is None:
            raise ValueError(f"{itv['interval_id']}: trading day not in the verified calendar")
        ctx = _context_for(canon[itv["symbol"]], sb[0], sb[1])
        ev = TE.collect_trade_evidence(client=fetch_client, interval=itv, out_dir=str(out_te), context_bars=ctx,
                                       full_window_max_bars=TE.D1_FULL_WINDOW_MAX_BARS, provider_host=host,
                                       max_pages=max_pages, session_bounds=sb, session_of=cal.classify_session)
        total_requests += int(ev["requests_made"])
        ev = {**ev, "meta_path": Path(ev["raw_meta_path"]), "gz_path": Path(ev["raw_gz_path"])}
        mine = sorted((r for r in recs if r.symbol == itv["symbol"] and r.timestamp_start_utc in set(itv["timestamps_utc"])),
                      key=lambda r: r.timestamp_start_utc)
        cls_rows = classify_interval_records(records=mine, evidence=ev, evidence_problem="", calendar=cal,
                                             halt_events=DEFAULT_OFFICIAL_HALT_EVENTS)
        rows += cls_rows
        w = ev["windows"][0]
        index.append({"interval_id": itv["interval_id"], "symbol": itv["symbol"], "trading_date": itv["trading_date"],
                      "bars": len(mine), "session_utc": [sb[0].isoformat(), sb[1].isoformat()],
                      "pages": w["pages_fetched"], "pagination_complete": w["pagination_complete"], "error": w["error"],
                      "trades_in_session": w["trades_in_window"], "duplicates_removed": w["duplicate_trades_removed"],
                      "conflicting_keys": w["conflicting_trade_keys"], "requests_made_this_run": ev["requests_made"],
                      "reused": ev["reused"], "rejected_previous_evidence": ev["rejected_previous_evidence"],
                      "rules_status": ev["rules_validation"]["status"],
                      "classes": dict(Counter(r["classification"] for r in cls_rows)),
                      "raw_meta_path": ev["raw_meta_path"], "raw_gz_path": ev["raw_gz_path"]})
        if log is not None:
            log(f"[full-session] {n}/{len(itvs)} {itv['interval_id']} pages={w['pages_fetched']} "
                f"complete={w['pagination_complete']} trades={w['trades_in_window']} "
                f"requests_this_run={total_requests} classes={index[-1]['classes']}")
    out_rep.mkdir(parents=True, exist_ok=True)
    summary = {"version": FULL_SESSION_RUN_VERSION, "intervals": len(itvs), "bars": len(rows),
               "requests_made_this_run": total_requests,
               "counts": dict(sorted(Counter(r["classification"] for r in rows).items())),
               "incomplete_intervals": [x["interval_id"] for x in index if not x["pagination_complete"]]}
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (out_rep / f"full_session_evidence_index.{stamp}.json").write_bytes(_dump({**summary, "intervals_detail": index}))
    (out_rep / f"full_session_bar_classification.{stamp}.json").write_bytes(_dump({**summary, "records": rows}))
    return {**summary, "index": index}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.2 / D4: full regular-session trade evidence for long missing intervals")
    ap.add_argument("--evidence-dir", required=True, help="the B2 gap-recovery output (interval inventory source)")
    ap.add_argument("--source-pilot-dir", required=True)
    ap.add_argument("--output-dir", required=True, help="new directory for the full-session evidence")
    ap.add_argument("--max-pages", type=int, default=TE.FULL_SESSION_MAX_PAGES)
    ap.add_argument("--offline", action="store_true", help="reuse verified archives only; never fetch")
    ap.add_argument("--dotenv", default=".env")
    a = ap.parse_args(argv)

    def factory() -> Any:
        from .gap_recovery import build_default_alpaca_client
        from .pilot_sip import _load_dotenv

        _load_dotenv(a.dotenv)
        c = build_default_alpaca_client()
        if c is None:
            raise RuntimeError("Alpaca credentials missing; cannot fetch full-session evidence")
        return c

    res = run_full_session_retrieval(evidence_dir=a.evidence_dir, source_pilot_dir=a.source_pilot_dir,
                                     output_dir=a.output_dir, client_factory=factory, max_pages=a.max_pages,
                                     offline=a.offline, log=print)
    print(json.dumps({k: v for k, v in res.items() if k != "index"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
