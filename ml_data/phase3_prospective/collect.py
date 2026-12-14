"""Prospective collection: SIP 5m bars -> V6 scanner replay -> frozen decision-time features -> frozen simulator.

Two layers:
  * ``process_symbol_batch`` (offline, deterministic, unit-tested on SYNTHETIC fixtures): one symbol's REGULAR bars of a
    batch (4 context sessions + target sessions) -> one partition record per target session with every scanner
    candidate, its features, its single disposition and its primary outcome.
  * ``fetch_batch`` (network; run only by the owner in a foreground PowerShell): Alpaca SIP through the Phase 1
    ingestion stack (raw pages archived + hashed, quality report, canonical manifests) and raw corporate actions.

Partitions are (symbol, trading_date), written once; a completed partition is never processed again. Nothing here
places an order, calls a broker, predicts, or reads any 2026 holdout outcome.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import spec as S

UTC = timezone.utc
FIVE_MIN = timedelta(minutes=5)
RESOLVED_STATES = ("POSITIVE", "NEGATIVE", "TIMEOUT")
UNRESOLVED_STATES = ("INVALID_DATA", "RIGHT_CENSORED", "NEUTRAL")
CA_SPLIT_GROUPS = ("forward_splits", "reverse_splits")
CA_UNSUPPORTED = {  # group -> (symbol field, date field)
    "spin_offs": ("source_symbol", "ex_date"), "unit_splits": ("old_symbol", "effective_date"),
    "cash_mergers": ("acquiree_symbol", "effective_date"), "stock_mergers": ("acquiree_symbol", "effective_date"),
    "stock_and_cash_mergers": ("acquiree_symbol", "effective_date"), "redemptions": ("symbol", "process_date"),
    "name_changes": ("old_symbol", "process_date"), "worthless_removals": ("symbol", "process_date"),
    "rights_distributions": ("source_symbol", "ex_date"), "stock_dividends": ("symbol", "ex_date"),
}


# ============================================================================================== small helpers
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def pretty(obj: Any) -> bytes:
    def clean(o: Any) -> Any:
        if isinstance(o, float):
            return None if (math.isnan(o) or math.isinf(o)) else o
        if isinstance(o, dict):
            return {str(k): clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        return o
    return (json.dumps(clean(obj), indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n").encode("utf-8")


def write_once(path: Path, data: bytes, *, allow_identical: bool = False) -> str:
    sha = hashlib.sha256(data).hexdigest()
    if path.exists():
        if allow_identical and sha256_file(path) == sha:
            return sha
        raise FileExistsError(f"{path} exists (write-once)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return sha


def append_jsonl(path: Path, rec: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as fh:
        fh.write((json.dumps(rec, sort_keys=True, default=str) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text("utf-8").splitlines() if x.strip()]


def prospective_candidate_id(scanner_candidate_id: str) -> str:
    """Stable study id: the scanner candidate id already hashes (generation, instrument, decision ts, setup id)."""
    return hashlib.sha256(f"{S.STUDY_ID}|{scanner_candidate_id}".encode()).hexdigest()[:32]


# ============================================================================================== sessions
def session_dates(sessions: Any, exchange: str, start: date, end: date) -> List[date]:
    out, d = [], start
    while d <= end:
        try:
            sessions.bounds(exchange, d)
            out.append(d)
        except Exception:  # noqa: BLE001 - not a trading day
            pass
        d += timedelta(days=1)
    return out


def first_complete_session_after(sessions: Any, ts: datetime, exchanges: Sequence[str] = ("XNYS", "XNAS")) -> Dict[str, Any]:
    d = ts.astimezone(UTC).date() - timedelta(days=1)
    for _ in range(30):
        d += timedelta(days=1)
        bounds = {}
        for ex in exchanges:
            try:
                bounds[ex] = sessions.bounds(ex, d)
            except Exception:  # noqa: BLE001
                bounds[ex] = None
        if all(b is not None for b in bounds.values()):
            if all(b[0] > ts for b in bounds.values()):
                o, c = bounds[exchanges[0]]
                return {"trading_date": d.isoformat(), "open_utc": o.isoformat(), "close_utc": c.isoformat()}
    raise RuntimeError("no complete session within 30 days")


def prior_sessions(sessions: Any, exchange: str, d: date, n: int) -> List[date]:
    out, x = [], d
    while len(out) < n:
        x -= timedelta(days=1)
        try:
            sessions.bounds(exchange, x)
            out.append(x)
        except Exception:  # noqa: BLE001
            pass
        if (d - x).days > 40:
            raise RuntimeError(f"could not find {n} prior sessions before {d}")
    return sorted(out)


# ============================================================================================== corporate actions
def ca_dates_from_pages(pages: Iterable[Mapping[str, Any]], symbol: str) -> Dict[str, List[str]]:
    splits, unsup = set(), set()
    for pg in pages:
        groups = (pg.get("body") or {}).get("corporate_actions") or {}
        for g in CA_SPLIT_GROUPS:
            for r in groups.get(g) or []:
                if r.get("symbol") == symbol and r.get("ex_date"):
                    splits.add(str(r["ex_date"])[:10])
        for g, (sf, df) in CA_UNSUPPORTED.items():
            for r in groups.get(g) or []:
                if r.get(sf) == symbol and r.get(df):
                    unsup.add(str(r[df])[:10])
    return {"split_ex_dates": sorted(splits), "unsupported_ca_dates": sorted(unsup)}


# ============================================================================================== features / provenance
def _missing_reason(name: str, n_window: int, htf_buckets: int) -> str:
    if name == "htf1h_ret_atr_signed":
        return "FEWER_THAN_4_COMPLETED_1H_BUCKETS" if htf_buckets < 4 else "ATR_UNDEFINED_OR_ZERO"
    if name == "trend_slope_atr_78_signed" and n_window < 78:
        return "FEWER_THAN_78_WINDOW_BARS"
    if n_window < 15:
        return "FEWER_THAN_15_WINDOW_BARS"
    return "ZERO_DENOMINATOR_OR_UNDEFINED"


def last_completed_1h(wbars: Sequence[Any]) -> Tuple[int, Optional[str]]:
    from ..phase3_research import features as FT

    closes = FT._buckets(wbars, 12)
    if not closes:
        return 0, None
    by: Dict[Tuple[date, int], Dict[int, Any]] = {}
    for b in wbars:
        by.setdefault((b.trading_date, b.slot // 12), {})[b.slot] = b
    done = []
    for (d, q), got in sorted(by.items()):
        lo, hi = q * 12, min(q * 12 + 12, 78)
        if all(s in got for s in range(lo, hi)):
            done.append(got[hi - 1].end.isoformat())
    return len(closes), done[-1]


def window_missing(sessions: Any, exchange: str, window: Sequence[Any], cand: Mapping[str, Any],
                   context_dates: Sequence[date]) -> Dict[str, Any]:
    """Expected 5m starts of the scanner window (calendar) vs bars present; also checks the window spans exactly the
    expected sessions (a whole absent session would otherwise silently shift the window)."""
    d = date.fromisoformat(cand["trading_date"])
    ws = date.fromisoformat(cand["source_5m"]["window_start_date"])
    exp_dates = [x for x in context_dates if ws <= x <= d]
    present = {b.start for b in window}
    dec_start = datetime.fromisoformat(cand["decision_bar_start_utc"])
    miss = []
    for x in exp_dates:
        for t in sessions.expected_starts(exchange, x):
            if t <= dec_start and t not in present:
                miss.append(t.isoformat())
    got_dates = sorted({b.trading_date for b in window})
    expected_n = S_HISTORY + 1
    absent = [x.isoformat() for x in exp_dates if x not in set(got_dates)]
    short = (not cand["source_5m"]["split_reset"]) and len(exp_dates) < expected_n
    return {"missing_bars": len(miss), "first_missing": miss[:5], "absent_sessions": absent,
            "window_sessions_expected": len(exp_dates), "window_sessions_found": len(got_dates),
            "window_short_of_history": bool(short)}


S_HISTORY = 4


def disposition(*, window_problems: Sequence[str], after_freeze: bool, eligible: bool, ca_complete: bool,
                unsupported_in_window: Sequence[str], missing: Mapping[str, Any], feats: Mapping[str, float],
                outcome: Mapping[str, Any]) -> Tuple[str, str]:
    """The single, ordered disposition (spec.DISPOSITIONS)."""
    if window_problems or not after_freeze:
        return "INVALID_SCANNER_STATE", "; ".join(list(window_problems) + ([] if after_freeze else ["decision <= freeze"]))
    if not eligible:
        return "QUALITY_RESTRICTED", "instrument outside the eligibility v3 training universe"
    if not ca_complete:
        return "QUALITY_RESTRICTED", "corporate-action coverage for the batch not COMPLETE"
    if unsupported_in_window:
        return "QUALITY_RESTRICTED", f"unsupported corporate action in window {list(unsupported_in_window)}"
    if missing["missing_bars"] or missing["absent_sessions"] or missing["window_short_of_history"]:
        return "MISSING_SOURCE_DATA", (f"{missing['missing_bars']} missing bars, absent sessions "
                                       f"{missing['absent_sessions']}, short={missing['window_short_of_history']}")
    if math.isnan(feats["htf1h_ret_atr_signed"]):
        return "INCOMPLETE_HTF_BAR", "htf1h_ret_atr_signed unavailable"
    if math.isnan(feats["trend_slope_atr_78_signed"]) or math.isnan(feats["reclaim_atr"]):
        return "INVALID_FEATURE_WINDOW", "trend_slope_atr_78_signed / reclaim_atr unavailable"
    st = outcome["outcome_state"]
    if st == "EXCLUDED":
        return "NOT_EXECUTED_PRIMARY", str(outcome.get("outcome_reason"))
    if st == "AMBIGUOUS":
        return "OUTCOME_AMBIGUOUS", "stop and target in the same bar"
    if st in UNRESOLVED_STATES:
        return "OUTCOME_UNRESOLVED", f"{st}: {outcome.get('outcome_reason')}"
    if st in RESOLVED_STATES:
        return "PRIMARY_ELIGIBLE_CANDIDATE", st
    return "OUTCOME_UNRESOLVED", f"unexpected state {st}"


# ============================================================================================== offline core
def process_symbol_batch(symbol: str, exchange: str, bars: Sequence[Any], *, target_dates: Sequence[date],
                         context_dates: Sequence[date], freeze_ts: datetime, split_dates: Sequence[date],
                         unsupported_dates: Sequence[date], ca_complete: bool, eligible: bool, spec: Any,
                         sessions: Any, source: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """{trading_date: partition record}. ``bars`` are hash-verified REGULAR bars of context + target sessions."""
    import bisect

    from ..phase2.bars import GapIndex, date_index
    from ..phase2.execution import simulate
    from ..phase2.scanner_replay import replay_symbol
    from ..phase3 import data as P3D
    from ..phase3_research import features as FT

    gaps = GapIndex([])
    cands, stats = replay_symbol(symbol, bars, split_dates=split_dates, unsupported_ca_dates=unsupported_dates,
                                 spec=spec, sessions=sessions, gaps=gaps) if bars else ([], {})
    dates, rng = date_index(bars) if bars else ([], {})
    starts = [b.start for b in bars]
    data_end = bars[-1].end if bars else None
    out: Dict[str, Dict[str, Any]] = {}
    for d in target_dates:
        o_, c_ = sessions.bounds(exchange, d)
        exp = sessions.expected_starts(exchange, d)
        day_bars = list(bars[rng[d][0]:rng[d][1]]) if d in rng else []
        have = {b.start for b in day_bars}
        recs = []
        for c in sorted((c for c in cands if c["trading_date"] == d.isoformat()), key=lambda c: c["decision_ts_utc"]):
            dec_ts = datetime.fromisoformat(c["decision_ts_utc"])
            w = FT.window_from_bars(bars, starts, c)
            probs = FT.verify_window(w, c)
            wb = FT.to_wbars(w)
            allf = FT.compute_features(wb, c)
            v1 = P3D.extract_features(c)
            n_htf, last_htf = last_completed_1h(wb)
            feats = {n: allf[n] for n in S.PRIMARY_NAMES}
            refs = {n: allf[n] for n in S.REDUNDANCY_REFERENCES}
            miss_reason = {n: _missing_reason(n, len(w), n_htf) for n, v in {**feats, **refs}.items() if math.isnan(v)}
            missing = window_missing(sessions, exchange, w, c, context_dates)
            idx = next(i for i, b in enumerate(day_bars) if b.end.isoformat() == c["decision_ts_utc"])
            outcome, _cf = simulate(c, day_bars, idx, spec=spec, sessions=sessions, gaps=gaps, data_end=data_end)
            disp, why = disposition(window_problems=probs, after_freeze=dec_ts > freeze_ts, eligible=eligible,
                                    ca_complete=ca_complete, unsupported_in_window=c["unsupported_ca_in_window"],
                                    missing=missing, feats=feats, outcome=outcome)
            recs.append({
                "prospective_candidate_id": prospective_candidate_id(c["candidate_id"]),
                "scanner_candidate_id": c["candidate_id"], "cohort": S.COHORT_LABEL, "symbol": symbol,
                "exchange": exchange, "instrument_id": c["instrument_id"], "side": c["side"], "setup": c["setup"],
                "trading_date": c["trading_date"], "decision_timestamp_utc": c["decision_ts_utc"],
                "decision_timestamp_exchange_local": dec_ts.astimezone(_NY()).isoformat(),
                "decision_bar_start_utc": c["decision_bar_start_utc"], "proposed_entry": c["proposed_entry"],
                "stop_loss": c["stop_loss"], "take_profit": c["take_profit"],
                "window": {"first_bar_start_utc": w[0].start.isoformat() if w else None,
                           "last_bar_end_utc": w[-1].end.isoformat() if w else None, "rows": len(w),
                           "sessions": sorted({b.trading_date.isoformat() for b in w}),
                           "input_snapshot_sha256": c["input_snapshot_sha256"], "verified": not probs,
                           "problems": probs, "split_reset": c["source_5m"]["split_reset"],
                           "htf1h_completed_buckets": n_htf, "htf1h_last_completed_bucket_end_utc": last_htf,
                           **missing},
                "features": feats, "comparator": {S.COMPARATOR["name"]: v1[S.COMPARATOR["name"]]},
                "v1_features": v1, "reference_features": refs, "feature_missing_reasons": miss_reason,
                "disposition": disp, "disposition_detail": why,
                "outcome": {k: outcome.get(k) for k in ("outcome_state", "outcome_reason", "simulator_version",
                                                         "executable_entry_price", "entry_ts_utc", "entry_price",
                                                         "entry_bar", "exit_reason", "exit_price", "exit_ts_utc",
                                                         "label_available_ts_utc", "gross_r", "cost_r", "net_r",
                                                         "adverse_gap_r")},
                "counterfactual_recorded": False,
            })
        if len({r["prospective_candidate_id"] for r in recs}) != len(recs):
            raise RuntimeError(f"duplicate prospective candidate id in {symbol} {d}")
        out[d.isoformat()] = {
            "symbol": symbol, "exchange": exchange, "trading_date": d.isoformat(), "cohort": S.COHORT_LABEL,
            "session_open_utc": o_.isoformat(), "session_close_utc": c_.isoformat(),
            "expected_bars": len(exp), "bars_present": len(day_bars),
            "missing_bars_in_session": len([t for t in exp if t not in have]),
            "session_status": ("NO_BARS_FOR_SESSION" if not day_bars else
                               "COMPLETE" if len(have) == len(exp) else "PARTIAL_PROVIDER_GAP_UNCLASSIFIED"),
            "candidates": recs, "candidate_count": len(recs),
            "disposition_counts": dict(Counter(r["disposition"] for r in recs)),
            "source": dict(source), "collector_version": S.COLLECTOR_VERSION,
            "synthetic": bool(source.get("synthetic", False)),
        }
    return out


def _NY():
    from zoneinfo import ZoneInfo

    return ZoneInfo("America/New_York")


# ============================================================================================== partition store
class PartitionStore:
    """Write-once (symbol, date) partitions + an append-only ledger; a completed partition is never reprocessed."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.ledger = self.root / "partition_ledger.jsonl"

    def path(self, symbol: str, d: str) -> Path:
        return self.root / "partitions" / symbol / f"{d}.json"

    def completed(self) -> Dict[Tuple[str, str], str]:
        return {(r["symbol"], r["trading_date"]): r["sha256"] for r in read_jsonl(self.ledger)}

    def is_done(self, symbol: str, d: str) -> bool:
        done = self.completed()
        if (symbol, d) not in done:
            return False
        p = self.path(symbol, d)
        if not p.exists() or sha256_file(p) != done[(symbol, d)]:
            raise RuntimeError(f"partition {symbol} {d} missing or changed after completion")
        return True

    def put(self, rec: Mapping[str, Any]) -> str:
        sym, d = rec["symbol"], rec["trading_date"]
        if self.is_done(sym, d):
            raise RuntimeError(f"partition {sym} {d} already completed")
        sha = write_once(self.path(sym, d), pretty(rec))
        append_jsonl(self.ledger, {"symbol": sym, "trading_date": d, "sha256": sha,
                                   "candidates": rec["candidate_count"], "session_status": rec["session_status"],
                                   "synthetic": rec.get("synthetic", False)})
        return sha

    def iter_records(self) -> Iterable[Dict[str, Any]]:
        for (sym, d), sha in sorted(self.completed().items()):
            p = self.path(sym, d)
            if sha256_file(p) != sha:
                raise RuntimeError(f"partition {sym} {d} hash mismatch")
            yield json.loads(p.read_text("utf-8"))


# ============================================================================================== network batch (owner-run)
def fetch_batch(*, prereg: Mapping[str, Any], through: date, root: Path, log: Callable[[str], None] = print,
                dotenv: str = ".env", now: Optional[datetime] = None) -> Dict[str, Any]:
    """Download one batch (context sessions + pending target sessions) for the whole universe. Network access."""
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..phase2.bars import SessionBook
    from ..pipeline.corporate_actions_raw import CorporateActionsRawCollector
    from ..pipeline.ingestion import AlpacaHistoricalIngestor, verify_sip_entitlement
    from ..pipeline.pilot_sip import _load_dotenv
    from ..pipeline.quality import CURRENT_NORMALIZATION_SEMANTICS
    from ..pipeline.corporate_actions import AdjustmentMode
    from ..pipeline.runner import build_default_alpaca_client
    from ..pipeline.storage_layers import RawProviderArchive, persist_three_layer_datasets
    from ..pipeline.download_tracker import DownloadIntegrityTracker
    from ..storage.checkpoints import IngestionCheckpointStore
    from ..storage.manifests import verify_manifest
    from ..universes.security_master import (InstrumentLifecycle, SecurityMasterRecord, SymbolMappingRecord,
                                             load_security_master_artifacts)

    now = now or datetime.now(UTC)
    sessions = SessionBook()
    start = date.fromisoformat(prereg["collection_start"]["trading_date"])
    limit = date.fromisoformat(prereg["collection_end_limit_date"])
    if through > limit:
        raise RuntimeError(f"--through {through} is beyond the pre-registered horizon {limit}")
    _o, close = sessions.bounds("XNYS", through)
    if now < close + timedelta(minutes=30):
        raise RuntimeError(f"session {through} not closed + 30 min (SIP recency); outcome not yet observable")
    store = PartitionStore(root)
    targets = [d for d in session_dates(sessions, "XNYS", start, through)]
    done_dates = {d for (_s, d) in store.completed()}
    pending = [d for d in targets if d.isoformat() not in done_dates or
               any(not store.path(sym, d.isoformat()).exists() for sym in prereg["universe"])]
    if not pending:
        return {"status": "NOTHING_PENDING", "through": through.isoformat()}
    b0, b1 = pending[0], pending[-1]
    ctx = prior_sessions(sessions, "XNYS", b0, S_HISTORY)
    batch_id = f"batch_{b0.isoformat()}_{b1.isoformat()}"
    bdir = root / "sip" / batch_id
    done_p = root / "batches" / f"{batch_id}.json"
    if done_p.exists():
        return {**json.loads(done_p.read_text("utf-8")), "resumed": True}
    lo_utc = sessions.bounds("XNYS", ctx[0])[0]
    hi_utc = sessions.bounds("XNYS", b1)[1] + timedelta(minutes=5)
    dot = _load_dotenv(dotenv)
    client = build_default_alpaca_client()
    if client is None:
        raise RuntimeError(f"Alpaca client unavailable (dotenv found={dot.get('found')}); no data fetched")
    ent = verify_sip_entitlement(client, probe_start_utc=lo_utc, probe_end_utc=lo_utc + timedelta(minutes=30))
    if not ent.entitled:
        raise RuntimeError(f"SIP entitlement failed ({ent.status}); IEX fallback forbidden; nothing fetched")
    log(f"[collect] {batch_id}: context {ctx[0]}..{ctx[-1]}, targets {b0}..{b1}, sip={ent.status}")
    master = load_security_master_artifacts(os.path.join("ml_data", "universes", "security_master"), verify_hashes=True)
    by_t = {s.current_ticker: s for s in master.securities.values()}
    cal = {m: USEquityCalendarAdapter(calendar_id=m) for m in ("XNAS", "XNYS")}
    raw_archive = RawProviderArchive(str(bdir / "raw"))
    tracker = DownloadIntegrityTracker(str(bdir / "download_tracker"))
    ing = AlpacaHistoricalIngestor(client=client, checkpoint_store=IngestionCheckpointStore(str(bdir / "checkpoints")),
                                   download_tracker=tracker, execution_id=f"phase3_2_{batch_id}", feed="sip",
                                   adjustment="raw", requests_per_second=3.0)
    # corporate actions (raw) for the batch window
    ca_dir = bdir / "corporate_actions"
    ca = CorporateActionsRawCollector(client=client, output_dir=ca_dir, log=log).fetch(
        symbols=list(prereg["universe"]), start=(ctx[0] - timedelta(days=7)).isoformat(),
        end=(b1 + timedelta(days=7)).isoformat())
    symbols_out: Dict[str, Any] = {}
    for n, sym in enumerate(prereg["universe"], 1):
        s0 = by_t[sym]
        if s0.instrument_id != prereg["universe"][sym]["instrument_id"]:
            raise RuntimeError(f"{sym}: security master instrument id drifted")
        ds = f"prosp_{sym.lower()}_{b0.isoformat()}_{b1.isoformat()}"
        can_man = bdir / "canonical" / "manifests" / f"{ds}_can_5m" / "v1.json"
        if can_man.exists():
            verify_manifest(str(can_man))
            symbols_out[sym] = {"canonical_manifest": str(can_man).replace("\\", "/"),
                                "canonical_manifest_sha256": sha256_file(can_man), "resumed": True}
            continue
        sec = SecurityMasterRecord(
            instrument_id=s0.instrument_id, issuer_id=s0.issuer_id, security_type=s0.security_type,
            exchange_mic=s0.exchange_mic, currency=s0.currency, primary_listing_id=s0.primary_listing_id,
            current_ticker=sym, historical_tickers=(sym,), listing_effective_utc=lo_utc,
            delisting_effective_utc=None, lifecycle_state=InstrumentLifecycle.ACTIVE, corporate_action_refs=(),
            source_provenance="phase3_2_prospective", source_verified=False, share_class=s0.share_class,
            security_id=s0.security_id)
        maps = [SymbolMappingRecord(instrument_id=s0.instrument_id, ticker=sym, exchange_mic=s0.exchange_mic,
                                    effective_start_utc=lo_utc, effective_end_utc=None,
                                    mapping_reason="INITIAL_LISTING", source_provenance="phase3_2_prospective")]
        ret = ing.fetch_instrument_5m(sec, symbol_mappings=maps, start_utc=lo_utc, end_utc=hi_utc,
                                      calendar=cal[s0.exchange_mic], require_verified_calendar=True)
        if not ret.raw_bars:
            symbols_out[sym] = {"status": ret.status, "error": ret.error_message, "canonical_manifest": None}
            log(f"[collect] [{n}] {sym}: NO RAW BARS ({ret.status})")
            continue
        req_meta = {"provider": "alpaca", "endpoint": ret.endpoint, "request_ids": list(ret.request_ids),
                    "page_tokens": list(ret.page_tokens), "pages_fetched": ret.pages_fetched,
                    "pagination_complete": ret.pagination_complete,
                    "retrieval_timestamp_utc": ret.retrieval_timestamp_utc, "response_status": ret.response_status}
        raw_rec, q_rep, cm, _res = persist_three_layer_datasets(
            raw_archive=raw_archive, canonical_root=str(bdir / "canonical"), research_root=str(bdir / "research"),
            instrument_id=s0.instrument_id, symbol=sym, exchange=s0.exchange_mic, expected_historical_tickers=(sym,),
            raw_bars=ret.raw_bars, calendar=cal[s0.exchange_mic], requested_start_utc=lo_utc,
            requested_end_utc=hi_utc, dataset_id=ds, dataset_version="v1", universe_version=S.STUDY_ID, feed="sip",
            adjustment_mode=AdjustmentMode.RAW, partial_policy="MARK", request_metadata=req_meta,
            raw_pages=ret.raw_pages or None, require_verified_calendar=True, partition_granularity="day",
            download_tracker=tracker, chunk_ids=ret.chunk_ids, normalization_semantics=CURRENT_NORMALIZATION_SEMANTICS)
        verify_manifest(str(can_man))
        symbols_out[sym] = {"status": ret.status, "canonical_manifest": str(can_man).replace("\\", "/"),
                            "canonical_manifest_sha256": sha256_file(can_man),
                            "raw_payload_sha256": ret.raw_payload_sha256, "pages": ret.pages_fetched,
                            "missing_expected_bars": q_rep.missing_expected_bars, "resumed": False}
        log(f"[collect] [{n}/{len(prereg['universe'])}] {sym}: {ret.status} pages={ret.pages_fetched} "
            f"missing={q_rep.missing_expected_bars}")
    man = {"batch_id": batch_id, "collector_version": S.COLLECTOR_VERSION, "prereg_sha256": prereg["_sha256"],
           "context_dates": [x.isoformat() for x in ctx], "target_dates": [x.isoformat() for x in pending],
           "request_window_utc": [lo_utc.isoformat(), hi_utc.isoformat()], "sip_entitlement": ent.status,
           "corporate_actions": {"status": ca["status"], "dir": str(ca_dir).replace("\\", "/"),
                                 "pages": ca["pages"]},
           "symbols": symbols_out, "fetched_at_utc": now.isoformat(), "synthetic": False}
    failed = [s_ for s_, v in symbols_out.items() if not v.get("canonical_manifest")]
    if failed or ca["status"] != "COMPLETE":
        man["status"] = "INCOMPLETE"
        write_once(root / "batches" / f"{batch_id}.incomplete.{now.strftime('%Y%m%dT%H%M%SZ')}.json", pretty(man))
        log(f"[collect] {batch_id} INCOMPLETE (failed symbols {failed}, CA {ca['status']}); rerun to resume")
        return man
    man["status"] = "COMPLETE"
    write_once(root / "batches" / f"{batch_id}.json", pretty(man))
    return man


def load_ca_pages(ca_dir: Path, recorded: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    pages = []
    for r in recorded:
        gz = (ca_dir / "pages" / r["file"]).read_bytes()
        if hashlib.sha256(gz).hexdigest() != r["gz_sha256"]:
            raise RuntimeError(f"CA page {r['file']} hash mismatch")
        pages.append(json.loads(gzip.decompress(gz)))
    return pages


def process_batch(man: Mapping[str, Any], *, prereg: Mapping[str, Any], root: Path,
                  log: Callable[[str], None] = print) -> Dict[str, Any]:
    """Offline: turn one downloaded batch into partitions (sequential, per symbol; skips completed partitions)."""
    from ..phase2.bars import SessionBook, load_regular_bars
    from ..phase2.spec import ExecutionSpec

    spec, sessions = ExecutionSpec(), SessionBook()
    store = PartitionStore(root)
    freeze = datetime.fromisoformat(prereg["prospective_freeze_timestamp_utc"])
    targets = [date.fromisoformat(x) for x in man["target_dates"]]
    ctx = [date.fromisoformat(x) for x in man["context_dates"]]
    ca_ok = man["corporate_actions"]["status"] == "COMPLETE"
    pages = load_ca_pages(Path(man["corporate_actions"]["dir"]), man["corporate_actions"]["pages"]) if ca_ok else []
    written = Counter()
    for sym, info in man["symbols"].items():
        uni = prereg["universe"][sym]
        todo = [d for d in targets if not store.is_done(sym, d.isoformat())]
        if not todo:
            continue
        cad = ca_dates_from_pages(pages, sym)
        src = {"batch_id": man["batch_id"], "canonical_manifest": info.get("canonical_manifest"),
               "canonical_manifest_sha256": info.get("canonical_manifest_sha256"),
               "raw_payload_sha256": info.get("raw_payload_sha256"), "corporate_actions_status":
               man["corporate_actions"]["status"], "ca_dates": cad, "synthetic": False}
        if info.get("canonical_manifest"):
            bars, _ = load_regular_bars([{"manifest": info["canonical_manifest"],
                                          "manifest_sha256": info["canonical_manifest_sha256"]}])
        else:
            bars = []
        recs = process_symbol_batch(sym, uni["exchange"], bars, target_dates=todo,
                                    context_dates=sorted(set(ctx) | set(targets)), freeze_ts=freeze,
                                    split_dates=[date.fromisoformat(x) for x in cad["split_ex_dates"]],
                                    unsupported_dates=[date.fromisoformat(x) for x in cad["unsupported_ca_dates"]],
                                    ca_complete=ca_ok, eligible=uni["eligible"], spec=spec, sessions=sessions,
                                    source=src)
        for d in todo:
            store.put(recs[d.isoformat()])
            written["partitions"] += 1
            written["candidates"] += recs[d.isoformat()]["candidate_count"]
        log(f"[process] {sym}: {len(todo)} partitions")
    return dict(written)


def status(root: Path, prereg: Mapping[str, Any]) -> Dict[str, Any]:
    """Monitoring (counts only — no association statistic)."""
    store = PartitionStore(root)
    led = read_jsonl(store.ledger)
    disp: Counter = Counter()
    sess: Counter = Counter()
    miss: Counter = Counter()
    n_c = 0
    last = None
    for rec in store.iter_records():
        sess[rec["session_status"]] += 1
        last = max(last or rec["trading_date"], rec["trading_date"])
        for c in rec["candidates"]:
            n_c += 1
            disp[c["disposition"]] += 1
            for f, r in c["feature_missing_reasons"].items():
                miss[f"{f}:{r}"] += 1
    return {"partitions": len(led), "synthetic_partitions": sum(1 for r in led if r.get("synthetic")),
            "last_collected_trading_date": last, "candidates": n_c, "dispositions": dict(disp),
            "primary_eligible": disp.get("PRIMARY_ELIGIBLE_CANDIDATE", 0),
            "frozen_target_n": prereg["power_analysis"]["frozen_target_n"], "session_status": dict(sess),
            "feature_missingness": dict(miss), "collection_end_limit_date": prereg["collection_end_limit_date"],
            "note": "monitoring only: no AUC, p-value or net-R association is computed before the analysis gate"}
