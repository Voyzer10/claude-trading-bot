"""Phase 1 Task 3 (network, user-run): SIP 5m bars for the 55 instruments without data (53 equities + SPY, QQQ).

Same storage as the canonical-v2 cohorts (``cohort_v2``): half-open windows, current session rules, verified
calendars, lifecycle-aware segments from security_master_v4 (exchange transfers split a year; instruments listed after
2019-12-31 start at their 12(b) registration date: no pre-listing request, no pre-listing bar).

* Identity PENDING_EVIDENCE instruments (BLK, META, RTX, QQQ) are fetched under their evidenced CURRENT ticker (Alpaca
  maps renamed symbols through ``asof``); their data stays NOT training-eligible until identity is verified.
* SPY lists on NYSE Arca (ARCX). No ARCX calendar provenance is archived, so its bars are archived RAW ONLY
  (exact provider payload + pages + hashes); canonical/research output waits for that evidence.
* Resumable: a segment whose manifests (or, raw-only, raw record) already exist and verify is skipped. Feed must be
  SIP (IEX fallback refused). Never writes into a pilot_sip_* directory.

    python -m ml_data.pipeline.final55_download --plan          # no network: prints the segment plan
    python -m ml_data.pipeline.final55_download --output-root local_market_data\\phase1_final55_v2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .cohort_v2 import DATASET_VERSION, Segment, listing_periods, plan_segments

UTC = timezone.utc
VERSION = "final55-download-v1"
BOUNDARY_ACTIVE_FROM = datetime(2019, 12, 31, tzinfo=UTC)
CANONICAL_MICS = ("XNAS", "XNYS")                    # exchanges with archived, verified calendar provenance


def instruments(master_v4_dir: Path) -> List[Dict[str, Any]]:
    from ..universes.security_master import load_security_master_artifacts

    master = load_security_master_artifacts(str(master_v4_dir / "equity_master"), verify_hashes=True)
    adj = json.loads((master_v4_dir / "identity_adjudication_v4.json").read_text(encoding="utf-8"))
    reg = json.loads((master_v4_dir / "etf_benchmark_registry.json").read_text(encoding="utf-8"))["records"]
    out: List[Dict[str, Any]] = []
    for sym, a in sorted(adj["equities_53"].items()):
        s = next(x for x in master.securities.values() if x.current_ticker == sym)
        if s.source_verified:
            periods = listing_periods(master, s.instrument_id)
            basis = a["listing"]["basis"]
        else:
            periods = [(s.exchange_mic, BOUNDARY_ACTIVE_FROM, None)]      # provisional: current, evidenced ticker/MIC
            basis = "PROVISIONAL_IDENTITY_PENDING"
        out.append({"symbol": sym, "instrument_id": s.instrument_id, "asset_class": "EQUITY", "periods": periods,
                    "identity": a["status"], "listing_basis": basis,
                    "canonical": all(m in CANONICAL_MICS for m, _, _ in periods)})
    cand = json.loads(Path("local_market_data/phase1_closure_v1/universe_contract_v1/us_etf_benchmarks_v1.draft.json")
                      .read_text(encoding="utf-8"))["members"]
    for r in reg:
        iid = next(m["instrument_id"] for m in cand if m["symbol"] == r["symbol"])
        mic = r["listing_mic"] or "UNKNOWN"
        out.append({"symbol": r["symbol"], "instrument_id": iid, "asset_class": "ETF",
                    "periods": [(mic, BOUNDARY_ACTIVE_FROM, None)], "identity": r["adjudication_status"],
                    "listing_basis": "ACTIVE_AT_BOUNDARY", "canonical": mic in CANONICAL_MICS})
    return out


def plan(master_v4_dir: Path) -> Dict[str, Any]:
    from .pilot_sip import YEAR_CHUNKS

    rows = []
    for ins in instruments(master_v4_dir):
        segs = plan_segments(ins["symbol"], ins["periods"], YEAR_CHUNKS)
        rows.append({**{k: v for k, v in ins.items() if k != "periods"},
                     "periods": [(m, s.isoformat(), e.isoformat() if e else None) for m, s, e in ins["periods"]],
                     "segments": [(g.dataset_base, g.exchange_mic, g.start_utc.isoformat(), g.end_utc.isoformat()) for g in segs]})
    return {"version": VERSION, "instruments": len(rows), "segments": sum(len(r["segments"]) for r in rows),
            "raw_only": [r["symbol"] for r in rows if not r["canonical"]],
            "identity_pending": [r["symbol"] for r in rows if r["identity"] != "VERIFIED"], "plan": rows}


def _proxy_security(ins: Mapping[str, Any], seg: Segment) -> Any:
    from ..universes.security_master import InstrumentLifecycle

    return SimpleNamespace(instrument_id=ins["instrument_id"], current_ticker=ins["symbol"], exchange_mic=seg.exchange_mic,
                           listing_effective_utc=seg.start_utc, delisting_effective_utc=None,
                           lifecycle_state=InstrumentLifecycle.ACTIVE)


def download(*, master_v4_dir: Path, output_root: Path, rps: float, dotenv: str, symbols: Optional[Sequence[str]] = None,
             log=print) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..storage.manifests import verify_manifest
    from ..universes.security_master import SymbolMappingRecord
    from ..storage.checkpoints import IngestionCheckpointStore
    from .download_tracker import DownloadIntegrityTracker
    from .ingestion import AlpacaHistoricalIngestor, verify_sip_entitlement
    from .pilot_sip import YEAR_CHUNKS, _load_dotenv
    from .quality import NORMALIZATION_SEMANTICS_V2
    from .runner import build_default_alpaca_client
    from .storage_layers import RawProviderArchive, persist_three_layer_datasets

    root = output_root.resolve()
    if any(p.name.startswith("pilot_sip_") for p in [root, *root.parents]):
        raise ValueError("refusing to write inside an original pilot_sip_* directory")
    root.mkdir(parents=True, exist_ok=True)
    _load_dotenv(dotenv)
    client = build_default_alpaca_client()
    if client is None:
        raise RuntimeError("Alpaca client could not be built from .env (ALPACA_KEY_ID / ALPACA_SECRET_KEY)")
    ent = verify_sip_entitlement(client, probe_start_utc=datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
                                 probe_end_utc=datetime(2026, 11, 25, 15, 0, tzinfo=UTC))
    if not ent.entitled:
        raise RuntimeError(f"SIP entitlement failed (IEX fallback forbidden): {ent.status}")
    ingestor = AlpacaHistoricalIngestor(client=client, checkpoint_store=IngestionCheckpointStore(str(root / "checkpoints")),
                                        download_tracker=DownloadIntegrityTracker(str(root / "download_tracker")),
                                        execution_id="phase1_final55_20200101", feed="sip", adjustment="raw",
                                        requests_per_second=rps)
    raw = RawProviderArchive(str(root / "raw" / "us_5m_sip"))
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in CANONICAL_MICS}
    status_dir = root / "segment_status"
    status_dir.mkdir(exist_ok=True)
    results: List[Dict[str, Any]] = []
    todo = [i for i in instruments(master_v4_dir) if not symbols or i["symbol"] in symbols]
    for n, ins in enumerate(todo, 1):
        for seg in plan_segments(ins["symbol"], ins["periods"], YEAR_CHUNKS):
            st_path = status_dir / f"{seg.dataset_base}.json"
            rec: Dict[str, Any] = {"symbol": ins["symbol"], "segment": seg.dataset_base, "exchange_mic": seg.exchange_mic,
                                   "window": [seg.start_utc.isoformat(), seg.end_utc.isoformat()], "canonical": ins["canonical"]}
            can_p = root / "canonical" / "manifests" / f"{seg.dataset_base}_can_5m" / f"{DATASET_VERSION}.json"
            if ins["canonical"] and can_p.is_file():
                try:
                    verify_manifest(str(can_p))
                    rec.update(state="REUSED_VERIFIED")
                    results.append(rec)
                    continue
                except Exception as exc:  # noqa: BLE001 - a damaged output is reported, never overwritten
                    rec.update(state="FAILED_EXISTING_OUTPUT", error=str(exc)[:300])
                    results.append(rec)
                    continue
            if not ins["canonical"] and raw.load_record(symbol=ins["symbol"], instrument_id=ins["instrument_id"],
                                                        requested_start_utc=seg.start_utc, requested_end_utc=seg.end_utc):
                rec.update(state="REUSED_RAW")
                results.append(rec)
                continue
            sec = _proxy_security(ins, seg)
            maps = [SymbolMappingRecord(ins["instrument_id"], ins["symbol"], seg.exchange_mic, seg.start_utc, seg.end_utc,
                                        "INITIAL_LISTING", VERSION)]
            try:
                ret = ingestor.fetch_instrument_5m(sec, symbol_mappings=maps, start_utc=seg.start_utc, end_utc=seg.end_utc,
                                                   calendar=cals.get(seg.exchange_mic), require_verified_calendar=ins["canonical"])
                meta = {"endpoint": "/v2/stocks/bars", "provider": "alpaca", "pagination_complete": ret.pagination_complete,
                        "pages_fetched": ret.pages_fetched, "request_ids": list(ret.request_ids),
                        "page_tokens": list(ret.page_tokens), "response_status": ret.response_status}
                if not ret.pagination_complete:
                    rec.update(state="FAILED_PAGINATION", retrieval_status=ret.status, error=ret.error_message)
                elif ins["canonical"] and ret.raw_bars:
                    _, q, can_man, res = persist_three_layer_datasets(
                        raw_archive=raw, canonical_root=str(root / "canonical"), research_root=str(root / "research"),
                        instrument_id=ins["instrument_id"], symbol=ins["symbol"], exchange=seg.exchange_mic,
                        asset_class=ins["asset_class"], raw_bars=ret.raw_bars, calendar=cals[seg.exchange_mic],
                        requested_start_utc=seg.start_utc, requested_end_utc=seg.end_utc, dataset_id=seg.dataset_base,
                        dataset_version=DATASET_VERSION, universe_version="phase1-final55-v2", partial_policy="MARK",
                        request_metadata=meta, raw_pages=ret.raw_pages, require_verified_calendar=True,
                        normalization_semantics=NORMALIZATION_SEMANTICS_V2)
                    rec.update(state="ARCHIVED_THIS_RUN", rows=can_man.row_count, raw_rows=len(ret.raw_bars),
                               retrieval_status=ret.status)
                else:
                    r = raw.write_raw(symbol=ins["symbol"], instrument_id=ins["instrument_id"], feed="sip", timeframe="5m",
                                      requested_start_utc=seg.start_utc, requested_end_utc=seg.end_utc, raw_bars=ret.raw_bars,
                                      request_metadata=meta, raw_pages=ret.raw_pages)
                    rec.update(state="RAW_ARCHIVED_THIS_RUN" if ret.raw_bars else "NO_BARS_RETURNED", raw_rows=len(ret.raw_bars),
                               raw_sha256=r.raw_sha256, retrieval_status=ret.status)
            except Exception as exc:  # noqa: BLE001 - isolate: record and continue with independent segments
                rec.update(state="FAILED", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            st_path.write_text(json.dumps(rec, indent=2, default=str) + "\n", encoding="utf-8")
            results.append(rec)
            log(f"[final55] {n}/{len(todo)} {seg.dataset_base} {seg.exchange_mic} {rec['state']} rows={rec.get('rows', rec.get('raw_rows'))}")
    from collections import Counter

    summ = {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "segments": len(results),
            "state_counts": dict(Counter(r["state"] for r in results)),
            "unresolved": [r["segment"] for r in results if r["state"].startswith("FAILED") or r["state"] == "NO_BARS_RETURNED"],
            "results": results}
    (root / "reports").mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (root / "reports" / f"download_status.{stamp}.json").write_text(json.dumps(summ, indent=2, default=str) + "\n", encoding="utf-8")
    return summ


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SIP 5m bars for the 55 additional instruments (foreground, resumable)")
    ap.add_argument("--master-v4-dir", default="local_market_data/phase1_closure_v1/security_master_v4")
    ap.add_argument("--output-root", default="local_market_data/phase1_final55_v2")
    ap.add_argument("--plan", action="store_true", help="print the plan only (no credentials, no network)")
    ap.add_argument("--symbols", nargs="*", default=None)
    ap.add_argument("--rps", type=float, default=3.0)
    ap.add_argument("--dotenv", default=".env")
    a = ap.parse_args(argv)
    if a.plan:
        p = plan(Path(a.master_v4_dir))
        print(json.dumps({k: v for k, v in p.items() if k != "plan"}, indent=2))
        for r in p["plan"]:
            print(f"  {r['symbol']:5} {r['asset_class']:6} identity={r['identity']:16} canonical={r['canonical']!s:5} "
                  f"segments={len(r['segments'])} first={r['segments'][0][2][:10] if r['segments'] else '-'}")
        return 0
    s = download(master_v4_dir=Path(a.master_v4_dir), output_root=Path(a.output_root), rps=a.rps, dotenv=a.dotenv,
                 symbols=a.symbols, log=lambda m: print(m, flush=True))
    print(json.dumps({k: v for k, v in s.items() if k != "results"}, indent=2))
    return 0 if not s["unresolved"] else 3


if __name__ == "__main__":
    sys.exit(main())
