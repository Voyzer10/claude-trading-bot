"""Phase 1 Priority 4: Historical 5-Minute Missing Candle Investigation, Classification & Selective Recovery."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.candle_store import CanonicalCandleStore, _partition_content_hash
from ..storage.canonical_schema import CanonicalCandle, SchemaValidationError
from ..storage.checkpoints import IngestionCheckpointStore
from ..storage.manifests import DatasetManifest, compute_file_sha256, verify_manifest, write_manifest
from ..storage.parquet import read_candles_parquet
from ..universes.security_master import load_security_master_artifacts
from ..us.client import AlpacaDataClient
from ..us.config import NY_TZ
from ..us.historical import expected_us_session_timestamps
from .corporate_actions import AdjustmentMode, apply_corporate_actions
from .gap_reports import render_gap_recovery_markdown, residual_policy
from .pilot_sip import PILOT_END_UTC, PILOT_START_UTC, PILOT_SYMBOLS_20, YEAR_CHUNKS, _load_dotenv
from .quality import measure_and_normalize_raw_bars, verify_calendar_coverage
from .runner import build_default_alpaca_client
from .storage_layers import RawProviderArchive, aggregate_context_bars, replay_dataset

UTC = timezone.utc
GAP_RECOVERY_PIPELINE_VERSION = "gap-recovery-v1.0.0"
DEFAULT_SOURCE_PILOT_DIR = "pilot_sip_desktop_v1"
DEFAULT_REPAIRS_DIR = "pilot_sip_repairs_v1"
DEFAULT_CA_DIR = "pilot_sip_corporate_actions_v1"
DEFAULT_CAL_PROV_DIR = "pilot_sip_calendar_provenance_v1"
DEFAULT_OUTPUT_DIR = "pilot_sip_gap_recovery_v1"
DEFAULT_SECURITY_MASTER_DIR = os.path.join("ml_data", "universes", "security_master")

# Minute-bar OHLC-excluded SIP trade conditions per archived Alpaca Market Data FAQ:
# Odd lot ('I'), Average Price ('W'), Sold Out Of Sequence ('Z'), Derivatively Priced ('4'),
# Official Open ('Q'), Official Close ('M'), Extended Hours ('T','U'), Contingent ('V'), Cash/NextDay ('C','N','R'), etc.
NON_OHLC_UPDATE_TRADE_CONDITIONS = frozenset(
    {"I", "W", "Z", "4", "Q", "C", "G", "H", "M", "N", "P", "R", "T", "U", "V", "7", "9"}
)


class GapClassification(str, Enum):
    VERIFIED_MARKET_WIDE_HALT = "VERIFIED_MARKET_WIDE_HALT"
    VERIFIED_SYMBOL_SPECIFIC_HALT = "VERIFIED_SYMBOL_SPECIFIC_HALT"
    VERIFIED_NO_TRADE = "VERIFIED_NO_TRADE"
    RECOVERED_FROM_ALPACA = "RECOVERED_FROM_ALPACA"
    PROVIDER_DATA_GAP = "PROVIDER_DATA_GAP"
    PRE_LISTING_OR_POST_DELISTING = "PRE_LISTING_OR_POST_DELISTING"
    CALENDAR_MISMATCH = "CALENDAR_MISMATCH"
    UNRESOLVED = "UNRESOLVED"
    CONFLICTING_SOURCE_DATA = "CONFLICTING_SOURCE_DATA"


@dataclass(frozen=True)
class MissingCandleRecord:
    instrument_id: str
    symbol: str
    exchange: str
    year: int
    timestamp_start_utc: str
    timestamp_end_utc: str
    timestamp_start_ny: str
    timestamp_end_ny: str
    trading_date: str
    trading_session: str
    calendar_version: str
    source_dataset_id: str
    source_manifest_id: str
    source_manifest_sha256: str
    raw_meta_path: str
    raw_meta_sha256: str


@dataclass(frozen=True)
class OfficialHaltEvent:
    event_id: str
    event_type: str  # "MWCB" or "SYMBOL_SPECIFIC_HALT"
    trading_date: str
    halt_trigger_et: str
    halt_resume_et: str
    affected_window_start_utc: str
    affected_window_end_utc: str
    symbols: Tuple[str, ...]  # empty tuple means market-wide across all symbols
    reopening_auction_extension_symbols: Tuple[str, ...]
    extended_window_end_utc: Optional[str]
    authority: str
    document_ref: str
    source_url: str
    archived_evidence_file: Optional[str]
    notes: str


# Authoritative regulatory halt registry built from archived SEC & NYSE primary sources
DEFAULT_OFFICIAL_HALT_EVENTS: Tuple[OfficialHaltEvent, ...] = (
    OfficialHaltEvent(
        event_id="MWCB_2020_03_09_L1",
        event_type="MWCB",
        trading_date="2020-03-09",
        halt_trigger_et="09:34:13",
        halt_resume_et="09:49:13",
        affected_window_start_utc="2020-03-09T13:35:00+00:00",
        affected_window_end_utc="2020-03-09T13:45:00+00:00",
        symbols=(),
        reopening_auction_extension_symbols=("JPM", "PG", "XOM"),
        extended_window_end_utc="2020-03-09T13:50:00+00:00",
        authority="SEC / MWCB Working Group / FINRA Rule 6121 / NYSE / Nasdaq",
        document_ref="Report of the MWCB Working Group Regarding March 2020 Events; SEC Release No. 34-92428",
        source_url="https://www.nyse.com/publicdocs/nyse/markets/nyse/Report_of_the_Market-Wide_Circuit_Breaker_Working_Group.pdf",
        archived_evidence_file="halts/evidence/mwcb_working_group_report_2021.pdf",
        notes="Level 1 MWCB (S&P 500 -7%) triggered 09:34:13 ET; reopening at 09:49:13 ET; JPM/PG/XOM NYSE reopening auctions completed after 09:50:00 ET.",
    ),
    OfficialHaltEvent(
        event_id="MWCB_2020_03_12_L1",
        event_type="MWCB",
        trading_date="2020-03-12",
        halt_trigger_et="09:35:44",
        halt_resume_et="09:50:44",
        affected_window_start_utc="2020-03-12T13:40:00+00:00",
        affected_window_end_utc="2020-03-12T13:50:00+00:00",
        symbols=(),
        reopening_auction_extension_symbols=("PG",),
        extended_window_end_utc="2020-03-12T13:55:00+00:00",
        authority="SEC / MWCB Working Group / FINRA Rule 6121 / NYSE / Nasdaq",
        document_ref="Report of the MWCB Working Group Regarding March 2020 Events; SEC Release No. 34-92428",
        source_url="https://www.nyse.com/publicdocs/nyse/markets/nyse/Report_of_the_Market-Wide_Circuit_Breaker_Working_Group.pdf",
        archived_evidence_file="halts/evidence/mwcb_working_group_report_2021.pdf",
        notes="Level 1 MWCB triggered 09:35:44 ET; reopening at 09:50:44 ET; PG NYSE reopening auction completed after 09:55:00 ET.",
    ),
    OfficialHaltEvent(
        event_id="MWCB_2020_03_16_L1",
        event_type="MWCB",
        trading_date="2020-03-16",
        halt_trigger_et="09:30:01",
        halt_resume_et="09:45:01",
        affected_window_start_utc="2020-03-16T13:35:00+00:00",
        affected_window_end_utc="2020-03-16T13:45:00+00:00",
        symbols=(),
        reopening_auction_extension_symbols=(),
        extended_window_end_utc=None,
        authority="SEC / MWCB Working Group / FINRA Rule 6121 / NYSE / Nasdaq",
        document_ref="Report of the MWCB Working Group Regarding March 2020 Events; SEC Release No. 34-92428",
        source_url="https://www.nyse.com/publicdocs/nyse/markets/nyse/Report_of_the_Market-Wide_Circuit_Breaker_Working_Group.pdf",
        archived_evidence_file="halts/evidence/mwcb_working_group_report_2021.pdf",
        notes="Level 1 MWCB triggered 09:30:01 ET; 15-min market-wide halt through 09:45:01 ET.",
    ),
    OfficialHaltEvent(
        event_id="MWCB_2020_03_18_L1",
        event_type="MWCB",
        trading_date="2020-03-18",
        halt_trigger_et="12:56:17",
        halt_resume_et="13:11:17",
        affected_window_start_utc="2020-03-18T17:00:00+00:00",
        affected_window_end_utc="2020-03-18T17:10:00+00:00",
        symbols=(),
        reopening_auction_extension_symbols=(),
        extended_window_end_utc=None,
        authority="SEC / MWCB Working Group / FINRA Rule 6121 / NYSE / Nasdaq",
        document_ref="Report of the MWCB Working Group Regarding March 2020 Events; SEC Release No. 34-92428",
        source_url="https://www.nyse.com/publicdocs/nyse/markets/nyse/Report_of_the_Market-Wide_Circuit_Breaker_Working_Group.pdf",
        archived_evidence_file="halts/evidence/mwcb_working_group_report_2021.pdf",
        notes="Level 1 MWCB triggered 12:56:17 ET; scheduled reopening 13:11:17 ET.",
    ),
    OfficialHaltEvent(
        event_id="NYSE_2023_01_24_PILLAR_LULD_WMT",
        event_type="SYMBOL_SPECIFIC_HALT",
        trading_date="2023-01-24",
        halt_trigger_et="09:30:00",
        halt_resume_et="09:40:00",
        affected_window_start_utc="2023-01-24T14:35:00+00:00",
        affected_window_end_utc="2023-01-24T14:40:00+00:00",
        symbols=("WMT",),
        reopening_auction_extension_symbols=(),
        extended_window_end_utc=None,
        authority="SEC Enforcement Order / NYSE Pillar DR Incident (Reg SCI)",
        document_ref="SEC Release No. 34-104934 (Administrative Proceeding; Jan 24, 2023 NYSE opening auction failure & 84 LULD pauses)",
        source_url="https://www.sec.gov/files/litigation/admin/2026/34-104934.pdf",
        archived_evidence_file="halts/evidence/sec_34_104934_nyse_opening_auctions.pdf",
        notes="NYSE Pillar DR misconfiguration skipped opening auctions for 2,824 securities causing WMT 14:30Z swing (142.64-151.89) and LULD volatility pause with 0 trades during 09:35-09:40 ET.",
    ),
)


def _json_dumps_canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, payload: Any) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    path.write_text(text, encoding="utf-8")
    return compute_file_sha256(str(path))


def _write_gzip_json(path: Path, payload: Any) -> Tuple[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    compressed = gzip.compress(raw, mtime=0)
    path.write_bytes(compressed)
    return _sha256_bytes(compressed), _sha256_bytes(raw)


def snapshot_directory_stats(dirs: Sequence[str | Path]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for d in dirs:
        p = Path(d)
        if not p.exists():
            out[str(d)] = {"exists": False, "file_count": 0, "total_bytes": 0}
            continue
        files = [f for f in p.rglob("*") if f.is_file()]
        out[str(d)] = {
            "exists": True,
            "file_count": len(files),
            "total_bytes": sum(f.stat().st_size for f in files),
        }
    return out


def _index_raw_meta_files(raw_dir: Path) -> Dict[Tuple[str, str, str], Tuple[str, str, Dict[str, Any]]]:
    """Index raw .meta.json files by (symbol, requested_start_utc_iso, requested_end_utc_iso)."""
    index: Dict[Tuple[str, str, str], Tuple[str, str, Dict[str, Any]]] = {}
    for meta_path in sorted(raw_dir.glob("*.meta.json")):
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        sym = str(payload.get("symbol") or "").upper()
        req_s = datetime.fromisoformat(str(payload["requested_start_utc"])).astimezone(UTC).isoformat()
        req_e = datetime.fromisoformat(str(payload["requested_end_utc"])).astimezone(UTC).isoformat()
        sha = compute_file_sha256(str(meta_path))
        index[(sym, req_s, req_e)] = (str(meta_path).replace("\\", "/"), sha, payload)
    return index


def build_contiguous_intervals(records: Sequence[MissingCandleRecord]) -> List[Dict[str, Any]]:
    """Group 5-minute missing candles into contiguous regular-session UTC intervals per (symbol, trading_date)."""
    if not records:
        return []
    ordered = sorted(records, key=lambda r: (r.symbol, r.trading_date, r.timestamp_start_utc))
    intervals: List[Dict[str, Any]] = []
    cur: List[MissingCandleRecord] = []
    for rec in ordered:
        ts_start = datetime.fromisoformat(rec.timestamp_start_utc)
        if not cur:
            cur = [rec]
            continue
        prev = cur[-1]
        prev_end = datetime.fromisoformat(prev.timestamp_end_utc)
        if rec.symbol == prev.symbol and rec.trading_date == prev.trading_date and ts_start == prev_end:
            cur.append(rec)
        else:
            intervals.append(_finalize_interval(cur))
            cur = [rec]
    if cur:
        intervals.append(_finalize_interval(cur))
    return intervals


def _finalize_interval(group: Sequence[MissingCandleRecord]) -> Dict[str, Any]:
    first = group[0]
    last = group[-1]
    t0_ny = datetime.fromisoformat(first.timestamp_start_ny)
    t1_ny = datetime.fromisoformat(last.timestamp_end_ny)
    return {
        "interval_id": f"{first.symbol}_{first.trading_date}_{t0_ny.strftime('%H%M')}_{t1_ny.strftime('%H%M')}",
        "symbol": first.symbol,
        "instrument_id": first.instrument_id,
        "exchange": first.exchange,
        "year": first.year,
        "trading_date": first.trading_date,
        "trading_session": first.trading_session,
        "bar_count": len(group),
        "interval_start_utc": first.timestamp_start_utc,
        "interval_end_utc": last.timestamp_end_utc,
        "interval_start_ny": first.timestamp_start_ny,
        "interval_end_ny": last.timestamp_end_ny,
        "window_et_hhmm": f"{t0_ny.strftime('%H:%M')}-{t1_ny.strftime('%H:%M')}",
        "source_manifest_ids": sorted({r.source_manifest_id for r in group}),
        "timestamps_utc": [r.timestamp_start_utc for r in group],
    }


def _interval_probe_windows(interval: Dict[str, Any]) -> List[Tuple[datetime, datetime]]:
    """Return full exact interval slices for short gaps (<=3 bars) or 3 probe 5m slices for multi-hour gaps."""
    ts_list = [datetime.fromisoformat(t).astimezone(UTC) for t in interval["timestamps_utc"]]
    if len(ts_list) <= 3:
        return [(ts_list[0], ts_list[-1] + timedelta(minutes=5))]
    mid_idx = len(ts_list) // 2
    selected = [ts_list[0], ts_list[mid_idx], ts_list[-1]]
    return [(t, t + timedelta(minutes=5)) for t in selected]


# Trade update statuses (Alpaca trade field ``u``) that withdraw a print from the tape: excluded from OHLC eligibility
# under the cancel-aware semantics. ``corrected`` marks the valid corrected record and stays eligible.
WITHDRAWN_TRADE_UPDATE_STATUSES = frozenset({"canceled", "incorrect"})


def _analyze_sip_trades(trades: Sequence[Dict[str, Any]], *, cancel_aware: bool = False) -> Dict[str, Any]:
    """Summarize SIP trade conditions and detect whether ALL trades carry non-OHLC-updating conditions.

    ``cancel_aware`` (eligibility semantics v2): prints whose update status is canceled / incorrect are not
    OHLC-eligible; they still count as raw prints and appear in the update-status histogram."""
    cond_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    size_ge_100 = 0
    ohlc_eligible_count = 0
    withdrawn = 0
    for tr in trades:
        conds = [str(c).strip() for c in (tr.get("c") or []) if str(c).strip()]
        cond_key = ",".join(conds) if conds else "<NONE>"
        cond_counts[cond_key] += 1
        upd = tr.get("u")
        status_counts[str(upd) if upd else "<NONE>"] += 1
        size = int(tr.get("s") or 0)
        if size >= 100:
            size_ge_100 += 1
        is_withdrawn = cancel_aware and str(upd or "") in WITHDRAWN_TRADE_UPDATE_STATUSES
        withdrawn += is_withdrawn
        if not any(c in NON_OHLC_UPDATE_TRADE_CONDITIONS for c in conds) and not is_withdrawn:
            ohlc_eligible_count += 1
    out = {
        "total_trades": len(trades),
        "size_ge_100_count": size_ge_100,
        "ohlc_eligible_count": ohlc_eligible_count,
        "all_trades_bar_ineligible": len(trades) > 0 and ohlc_eligible_count == 0,
        "top_conditions": [{"conditions": k, "count": v} for k, v in cond_counts.most_common(10)],
    }
    if cancel_aware:
        out["update_status_counts"] = dict(sorted(status_counts.items()))
        out["withdrawn_prints_excluded"] = withdrawn
    return out


def match_official_halt_event(
    *,
    symbol: str,
    timestamp_start_utc: datetime,
    halt_events: Sequence[OfficialHaltEvent] = DEFAULT_OFFICIAL_HALT_EVENTS,
) -> Optional[OfficialHaltEvent]:
    """Match a missing candle timestamp against verified SEC/NYSE/MWCB regulatory halt events."""
    sym_u = symbol.upper()
    ts_u = timestamp_start_utc.astimezone(UTC)
    for ev in halt_events:
        if ev.symbols and sym_u not in ev.symbols:
            continue
        w0 = datetime.fromisoformat(ev.affected_window_start_utc).astimezone(UTC)
        w1 = datetime.fromisoformat(ev.affected_window_end_utc).astimezone(UTC)
        if ev.extended_window_end_utc and sym_u in ev.reopening_auction_extension_symbols:
            w1 = max(w1, datetime.fromisoformat(ev.extended_window_end_utc).astimezone(UTC))
        if w0 <= ts_u < w1:
            return ev
    return None


def classify_missing_timestamp(
    record: MissingCandleRecord,
    *,
    recovered_bars_by_ts: Dict[datetime, Dict[str, Any]],
    conflict_timestamps: set[datetime],
    validated_recovered_ts: set[datetime],
    invalid_recovered_ts: set[datetime],
    trade_summary: Dict[str, Any],
    calendar: USEquityCalendarAdapter,
    listing_effective_utc: datetime = PILOT_START_UTC,
    delisting_effective_utc: Optional[datetime] = None,
    halt_events: Sequence[OfficialHaltEvent] = DEFAULT_OFFICIAL_HALT_EVENTS,
) -> Tuple[GapClassification, Dict[str, Any]]:
    """Assign an authoritative, evidence-backed GapClassification enum for a single missing timestamp."""
    ts_u = datetime.fromisoformat(record.timestamp_start_utc).astimezone(UTC)
    ts_ny = ts_u.astimezone(NY_TZ)

    if ts_u in conflict_timestamps:
        return GapClassification.CONFLICTING_SOURCE_DATA, {"reason": "Source bar conflict detected against canonical baseline"}

    if ts_u in recovered_bars_by_ts:
        if ts_u in validated_recovered_ts:
            return GapClassification.RECOVERED_FROM_ALPACA, {"reason": "Valid SIP RAW 5m bar returned by Alpaca selective re-query"}
        if ts_u in invalid_recovered_ts:
            return GapClassification.CONFLICTING_SOURCE_DATA, {"reason": "Recovered Alpaca bar failed canonical OHLCV/session validation"}

    if ts_u < listing_effective_utc or (delisting_effective_utc is not None and ts_u >= delisting_effective_utc):
        return GapClassification.PRE_LISTING_OR_POST_DELISTING, {"reason": "Timestamp outside security master listing period"}

    if not calendar.is_trading_day(ts_ny.date(), require_verified=True):
        return GapClassification.CALENDAR_MISMATCH, {"reason": "Date is not a verified trading day on exchange calendar"}
    sess = calendar.inner.classify_session(ts_u)
    if sess != "REGULAR":
        return GapClassification.CALENDAR_MISMATCH, {"reason": f"Expected REGULAR session, calendar classified as {sess}"}

    matched_halt = match_official_halt_event(symbol=record.symbol, timestamp_start_utc=ts_u, halt_events=halt_events)
    total_trades = int(trade_summary.get("total_trades") or 0)
    ohlc_eligible = int(trade_summary.get("ohlc_eligible_count") or 0)
    probe_windows = list(trade_summary.get("probe_windows") or [])
    # Absent or incomplete trade evidence is not "zero trades": without at least one retrieved probe window, and
    # with any window whose pagination is known to be incomplete, no halt / no-trade / provider-gap class can be
    # evidenced, so the bar stays UNRESOLVED (the counts above default to 0 when evidence is missing).
    if not probe_windows:
        return GapClassification.UNRESOLVED, {"reason": "No SIP trade evidence retrieved for this window"}
    if any(pw.get("pagination_complete") is False for pw in probe_windows):
        return GapClassification.UNRESOLVED, {"reason": "SIP trade evidence incomplete (pagination not exhausted)"}
    zero_trade_probes = sum(1 for pw in probe_windows if int(pw.get("trades_count") or 0) == 0)

    if matched_halt is not None and ohlc_eligible == 0:
        enum_val = (
            GapClassification.VERIFIED_MARKET_WIDE_HALT
            if matched_halt.event_type == "MWCB"
            else GapClassification.VERIFIED_SYMBOL_SPECIFIC_HALT
        )
        return enum_val, {
            "event_id": matched_halt.event_id,
            "authority": matched_halt.authority,
            "document_ref": matched_halt.document_ref,
            "archived_evidence_file": matched_halt.archived_evidence_file,
            "halt_trigger_et": matched_halt.halt_trigger_et,
            "halt_resume_et": matched_halt.halt_resume_et,
            "total_trades_in_window": total_trades,
            "ohlc_eligible_trades_in_window": ohlc_eligible,
            "top_conditions": trade_summary.get("top_conditions") or [],
        }

    if bool(trade_summary.get("all_trades_bar_ineligible")) and zero_trade_probes == 0:
        if trade_summary.get("eligibility_rules_validated") is False:
            # v2 evidence could not confirm that these condition rules reproduce the provider's own bars
            return GapClassification.UNRESOLVED, {
                "reason": "All trades OHLC-ineligible, but the eligibility rules were not validated against the "
                          f"provider's present bars ({trade_summary.get('eligibility_rules_status')})",
                "total_sip_trades": total_trades,
            }
        return GapClassification.VERIFIED_NO_TRADE, {
            "reason": f"Zero OHLC-eligible SIP prints in the window; all {total_trades} raw prints carry OHLC-excluding "
                      "conditions (see top_conditions)",
            "total_sip_trades": total_trades,
            "ohlc_eligible_trades": ohlc_eligible,
            "top_conditions": trade_summary.get("top_conditions") or [],
            "archived_evidence_file": "halts/evidence/alpaca_sip_trade_conditions_faq.html",
        }

    if matched_halt is None and (total_trades == 0 or zero_trade_probes > 0) and ohlc_eligible == 0:
        return GapClassification.PROVIDER_DATA_GAP, {
            "reason": "Alpaca /v2/stocks/bars returned 0 bars and the SIP trade evidence holds 0 OHLC-eligible prints; "
                      "no halt event in the registry matched (a registry miss is not evidence that no halt occurred)",
            "total_sip_trades_probed": total_trades,
            "ohlc_eligible_trades_probed": ohlc_eligible,
            "zero_trade_probe_windows": zero_trade_probes,
            "total_probe_windows": len(probe_windows),
            "top_conditions": trade_summary.get("top_conditions") or [],
        }

    return GapClassification.UNRESOLVED, {"reason": "Insufficient evidence to classify missing bar"}


def build_missing_candle_inventory(
    *,
    source_pilot_dir: str = DEFAULT_SOURCE_PILOT_DIR,
    output_dir: str = DEFAULT_OUTPUT_DIR,
    security_master_dir: str = DEFAULT_SECURITY_MASTER_DIR,
    symbols: Sequence[str] = PILOT_SYMBOLS_20,
    baseline_dirs: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Stage 1: Read-only audit extracting and reconciling every missing expected 5m regular-session bar."""
    src_root = Path(source_pilot_dir)
    out_root = Path(output_dir)
    inv_dir = out_root / "inventory"
    rep_dir = out_root / "reports"
    inv_dir.mkdir(parents=True, exist_ok=True)
    rep_dir.mkdir(parents=True, exist_ok=True)

    if baseline_dirs is None:
        baseline_dirs = [
            DEFAULT_SOURCE_PILOT_DIR,
            DEFAULT_REPAIRS_DIR,
            DEFAULT_CA_DIR,
            DEFAULT_CAL_PROV_DIR,
        ]
    baseline_snapshot = snapshot_directory_stats(baseline_dirs)
    _write_json(rep_dir / "baseline_directories_snapshot.json", baseline_snapshot)

    cov_path = src_root / "reports" / "pilot_sip_2020_2026_coverage.json"
    baseline_cov_by_sym: Dict[str, int] = {}
    baseline_cov_total: Optional[int] = None
    if cov_path.is_file():
        cov_data = json.loads(cov_path.read_text(encoding="utf-8"))
        for inst in cov_data.get("instruments", []):
            baseline_cov_by_sym[str(inst["symbol"]).upper()] = int(inst["missing_expected_bars"])
        baseline_cov_total = sum(baseline_cov_by_sym.values())

    sec_master = load_security_master_artifacts(security_master_dir, verify_hashes=True)
    sec_by_sym = {s.current_ticker.upper(): s for s in sec_master.securities.values()}

    raw_meta_index = _index_raw_meta_files(src_root / "raw" / "us_5m_sip")
    calendars = {
        "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
        "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
    }

    records: List[MissingCandleRecord] = []
    manifest_reconciliation: List[Dict[str, Any]] = []
    observed_all_by_sym: Dict[str, Dict[datetime, CanonicalCandle]] = defaultdict(dict)
    manifest_missing_sum_by_sym: Dict[str, int] = defaultdict(int)

    for sym in symbols:
        sym_u = sym.upper()
        if sym_u not in sec_by_sym:
            raise KeyError(f"Symbol {sym_u!r} missing from verified security master")
        sec = sec_by_sym[sym_u]

        for yr_label, _ys, _ye in YEAR_CHUNKS:
            ds_base = f"pilot_{sym_u.lower()}_{yr_label}"
            can_man_path = src_root / "canonical" / "manifests" / f"{ds_base}_can_5m" / "v1.json"
            can_man = verify_manifest(str(can_man_path))
            can_man_sha = compute_file_sha256(str(can_man_path))
            exch = str((can_man.quality_summary or {}).get("exchange_membership") or sec.exchange_mic)
            cal = calendars[exch]

            req_start = datetime.fromisoformat(can_man.requested_start_utc).astimezone(UTC)
            req_end = datetime.fromisoformat(can_man.requested_end_utc).astimezone(UTC)
            verify_calendar_coverage(cal, exchange=exch, start_utc=req_start, end_utc=req_end)

            meta_key = (sym_u, req_start.isoformat(), req_end.isoformat())
            raw_meta_path, raw_meta_sha, _raw_meta_obj = raw_meta_index[meta_key]
            instrument_id = can_man.instrument_ids[0] if can_man.instrument_ids else sec.instrument_id

            seen_chunk_ts: set[datetime] = set()
            chunk_row_total = 0
            for fp in can_man.file_paths:
                for candle in read_candles_parquet(fp):
                    chunk_row_total += 1
                    ts_u = candle.timestamp_start_utc.astimezone(UTC)
                    seen_chunk_ts.add(ts_u)
                    prev_c = observed_all_by_sym[sym_u].get(ts_u)
                    if prev_c is not None:
                        if (
                            prev_c.open != candle.open
                            or prev_c.high != candle.high
                            or prev_c.low != candle.low
                            or prev_c.close != candle.close
                            or prev_c.volume != candle.volume
                        ):
                            raise ValueError(f"Cross-chunk OHLCV mismatch for {sym_u} at {ts_u.isoformat()}")
                    else:
                        observed_all_by_sym[sym_u][ts_u] = candle

            if chunk_row_total != can_man.row_count:
                raise ValueError(f"Row count mismatch for {ds_base}: {chunk_row_total} != {can_man.row_count}")

            expected_ts = expected_us_session_timestamps(
                cal.inner,
                "5Min",
                req_start,
                req_end,
                require_verified=True,
            )
            missing_ts = [ts for ts in expected_ts if ts not in seen_chunk_ts]
            if len(missing_ts) != int(can_man.missing_timestamps_count):
                raise ValueError(
                    f"Missing count mismatch for {ds_base}: computed {len(missing_ts)} != manifest {can_man.missing_timestamps_count}"
                )
            manifest_missing_sum_by_sym[sym_u] += len(missing_ts)

            manifest_reconciliation.append(
                {
                    "symbol": sym_u,
                    "year": yr_label,
                    "exchange": exch,
                    "dataset_id": can_man.dataset_id,
                    "manifest_sha256": can_man_sha,
                    "row_count": can_man.row_count,
                    "expected_regular_bars": len(expected_ts),
                    "manifest_missing_count": can_man.missing_timestamps_count,
                    "computed_missing_count": len(missing_ts),
                    "raw_meta_path": raw_meta_path,
                    "raw_meta_sha256": raw_meta_sha,
                }
            )

            for ts_start in missing_ts:
                ts_start_u = ts_start.astimezone(UTC)
                ts_end_u = ts_start_u + timedelta(minutes=5)
                ts_start_ny = ts_start_u.astimezone(NY_TZ)
                ts_end_ny = ts_end_u.astimezone(NY_TZ)
                sess = cal.inner.classify_session(ts_start_u)
                cal_ver = cal.version_for_year(ts_start_ny.year, require_verified=True)
                records.append(
                    MissingCandleRecord(
                        instrument_id=instrument_id,
                        symbol=sym_u,
                        exchange=exch,
                        year=int(yr_label),
                        timestamp_start_utc=ts_start_u.isoformat(),
                        timestamp_end_utc=ts_end_u.isoformat(),
                        timestamp_start_ny=ts_start_ny.isoformat(),
                        timestamp_end_ny=ts_end_ny.isoformat(),
                        trading_date=ts_start_ny.date().isoformat(),
                        trading_session=sess,
                        calendar_version=cal_ver,
                        source_dataset_id=can_man.dataset_id,
                        source_manifest_id=f"{can_man.dataset_id}/{can_man.dataset_version}",
                        source_manifest_sha256=can_man_sha,
                        raw_meta_path=raw_meta_path,
                        raw_meta_sha256=raw_meta_sha,
                    )
                )

    sym_reconciliation: List[Dict[str, Any]] = []
    for sym in symbols:
        sym_u = sym.upper()
        sym_recs = [r for r in records if r.symbol == sym_u]
        cov_cnt = baseline_cov_by_sym.get(sym_u)
        man_cnt = manifest_missing_sum_by_sym[sym_u]
        if cov_cnt is not None and cov_cnt != man_cnt:
            raise ValueError(f"Baseline coverage mismatch for {sym_u}: coverage={cov_cnt} != inventory={man_cnt}")
        sym_reconciliation.append(
            {
                "symbol": sym_u,
                "exchange": sec_by_sym[sym_u].exchange_mic,
                "inventory_missing_bars": len(sym_recs),
                "manifest_missing_sum": man_cnt,
                "baseline_coverage_missing_bars": cov_cnt,
                "observed_canonical_5m_unique_bars": len(observed_all_by_sym[sym_u]),
            }
        )

    by_year = Counter(str(r.year) for r in records)
    by_exchange = Counter(r.exchange for r in records)
    by_date = Counter((r.exchange, r.trading_date) for r in records)
    intervals = build_contiguous_intervals(records)

    csv_path = inv_dir / "missing_candle_inventory.csv"
    fieldnames = list(MissingCandleRecord.__dataclass_fields__.keys())
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in records:
            writer.writerow(asdict(r))

    inv_payload = {
        "pipeline_version": GAP_RECOVERY_PIPELINE_VERSION,
        "generated_at_utc": datetime.now(tz=UTC).isoformat(),
        "source_pilot_dir": str(src_root),
        "total_missing_bars": len(records),
        "baseline_coverage_total": baseline_cov_total,
        "reconciles_to_baseline": (baseline_cov_total == len(records)) if baseline_cov_total is not None else None,
        "interval_count": len(intervals),
        "records": [asdict(r) for r in records],
    }
    inv_json_sha = _write_json(inv_dir / "missing_candle_inventory.json", inv_payload)
    inv_csv_sha = compute_file_sha256(str(csv_path))

    _write_json(inv_dir / "missing_by_symbol.json", {"symbols": sym_reconciliation, "total": len(records)})
    _write_json(
        inv_dir / "missing_by_year.json",
        {"years": {yr: by_year.get(yr, 0) for yr, _, _ in YEAR_CHUNKS}, "total": len(records)},
    )
    _write_json(inv_dir / "missing_by_exchange.json", {"exchanges": dict(sorted(by_exchange.items())), "total": len(records)})
    _write_json(
        inv_dir / "missing_by_date_exchange.json",
        {
            "dates": [
                {"exchange": exch, "trading_date": td, "missing_bars": cnt}
                for (exch, td), cnt in sorted(by_date.items())
            ]
        },
    )
    _write_json(inv_dir / "missing_intervals.json", {"total_intervals": len(intervals), "total_missing_bars": len(records), "intervals": intervals})
    _write_json(inv_dir / "manifest_reconciliation.json", {"chunks": manifest_reconciliation, "total_missing_bars": len(records)})

    return {
        "total_missing_bars": len(records),
        "baseline_coverage_total": baseline_cov_total,
        "reconciles_to_baseline": baseline_cov_total == len(records),
        "interval_count": len(intervals),
        "by_year": {yr: by_year.get(yr, 0) for yr, _, _ in YEAR_CHUNKS},
        "by_exchange": dict(sorted(by_exchange.items())),
        "date_exchange_counts": [{"exchange": exch, "trading_date": td, "missing_bars": cnt} for (exch, td), cnt in sorted(by_date.items())],
        "inventory_json_sha256": inv_json_sha,
        "inventory_csv_sha256": inv_csv_sha,
    }


def _fetch_paginated_alpaca_window(
    client: AlpacaDataClient,
    *,
    path: str,
    payload_key: str,
    symbol: str,
    start_utc: datetime,
    end_utc: datetime,
    extra_params: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], int, bool, List[Optional[str]]]:
    """Fetch all paginated rows from an Alpaca Market Data v2 endpoint without silent truncation."""
    items: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    tokens: List[Optional[str]] = []
    pages = 0
    while True:
        params: Dict[str, Any] = {
            "symbols": symbol,
            "start": start_utc.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "end": end_utc.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "feed": "sip",
            "limit": 10000,
        }
        if extra_params:
            params.update(extra_params)
        if page_token:
            params["page_token"] = page_token
        resp = client.request("data", path, params=params)
        pages += 1
        body = resp.body or {}
        rows = (body.get(payload_key) or {}).get(symbol, [])
        items.extend(rows)
        npt = body.get("next_page_token")
        tokens.append(npt)
        if not npt:
            return items, pages, True, tokens
        page_token = str(npt)


def _load_existing_canonical_by_symbol(
    src_root: Path,
    symbols: Sequence[str],
) -> Tuple[Dict[str, Dict[datetime, CanonicalCandle]], Dict[Tuple[str, str], DatasetManifest]]:
    candles_by_sym: Dict[str, Dict[datetime, CanonicalCandle]] = defaultdict(dict)
    manifests: Dict[Tuple[str, str], DatasetManifest] = {}
    for sym in symbols:
        sym_u = sym.upper()
        for yr_label, _ys, _ye in YEAR_CHUNKS:
            ds_base = f"pilot_{sym_u.lower()}_{yr_label}"
            man_path = src_root / "canonical" / "manifests" / f"{ds_base}_can_5m" / "v1.json"
            if not man_path.is_file():
                continue
            man = verify_manifest(str(man_path))
            manifests[(sym_u, yr_label)] = man
            for fp in man.file_paths:
                for c in read_candles_parquet(fp):
                    candles_by_sym[sym_u][c.timestamp_start_utc.astimezone(UTC)] = c
    return candles_by_sym, manifests


def check_gap_recovery_output_dir(source_pilot_dir: str, output_dir: str) -> None:
    """Refuse an output dir inside any pilot dataset, and refuse the first cohort's evidence dir for any other
    source: one cohort's evidence must never be written into, or mixed with, another cohort's."""
    out = Path(output_dir).resolve()
    src = Path(source_pilot_dir).resolve()
    if out == src or src in out.parents:
        raise ValueError(f"output_dir {out} is inside the source pilot dataset {src}")
    if out == Path(DEFAULT_OUTPUT_DIR).resolve() and src != Path(DEFAULT_SOURCE_PILOT_DIR).resolve():
        raise ValueError(f"{DEFAULT_OUTPUT_DIR} holds the first cohort's evidence; use a new --output-dir for {src.name}")


def run_recovery_and_audit(
    *,
    source_pilot_dir: str = DEFAULT_SOURCE_PILOT_DIR,
    repairs_dir: str = DEFAULT_REPAIRS_DIR,
    ca_dir: str = DEFAULT_CA_DIR,
    cal_prov_dir: str = DEFAULT_CAL_PROV_DIR,
    output_dir: str = DEFAULT_OUTPUT_DIR,
    security_master_dir: str = DEFAULT_SECURITY_MASTER_DIR,
    dotenv_path: str = ".env",
    client: Optional[AlpacaDataClient] = None,
    halt_events: Sequence[OfficialHaltEvent] = DEFAULT_OFFICIAL_HALT_EVENTS,
    symbols: Optional[Sequence[str]] = None,
    log: Optional[Callable[[str], None]] = None,
    full_window_max_bars: Optional[int] = None,
) -> Dict[str, Any]:
    """Stages 2-4: Selective Alpaca bars+trades verification, halt matching, reconciliation, and all reports.

    ``symbols``: the cohort whose source_pilot_dir is audited (default: the first pilot cohort). ``log``: receives one
    progress line per interval (the CLI prints them)."""
    check_gap_recovery_output_dir(source_pilot_dir, output_dir)
    out_root = Path(output_dir)
    src_root = Path(source_pilot_dir)
    cohort_symbols = list(symbols) if symbols is not None else list(PILOT_SYMBOLS_20)
    if full_window_max_bars is None and Path(source_pilot_dir).resolve() != Path(DEFAULT_SOURCE_PILOT_DIR).resolve():
        from .trade_evidence import D1_FULL_WINDOW_MAX_BARS

        full_window_max_bars = D1_FULL_WINDOW_MAX_BARS     # approved D1: only cohort 1 keeps the legacy probes
    trade_requests_total = 0
    rejected_evidence: List[Dict[str, Any]] = []
    inv_dir = out_root / "inventory"
    raw_bars_dir = out_root / "raw" / "bars_recovery"
    trade_ev_dir = out_root / "trade_evidence"
    halts_dir = out_root / "halts"
    ckpt_dir = out_root / "checkpoints"
    rep_dir = out_root / "reports"
    for d in (raw_bars_dir, trade_ev_dir, halts_dir, ckpt_dir, rep_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Ensure inventory exists and has latest schema (interval_id)
    if not (inv_dir / "missing_candle_inventory.json").is_file() or (
        (inv_dir / "missing_intervals.json").is_file()
        and any("interval_id" not in x for x in json.loads((inv_dir / "missing_intervals.json").read_text(encoding="utf-8")).get("intervals", []))
    ):
        build_missing_candle_inventory(
            source_pilot_dir=source_pilot_dir,
            output_dir=output_dir,
            security_master_dir=security_master_dir,
            symbols=cohort_symbols,
            baseline_dirs=[source_pilot_dir, repairs_dir, ca_dir, cal_prov_dir],
        )

    baseline_snapshot_path = rep_dir / "baseline_directories_snapshot.json"
    baseline_snapshot = json.loads(baseline_snapshot_path.read_text(encoding="utf-8"))

    # Write official halt registry + evidence sha256 index
    ev_manifest_path = halts_dir / "evidence" / "evidence_manifest.json"
    ev_manifest = json.loads(ev_manifest_path.read_text(encoding="utf-8")) if ev_manifest_path.is_file() else []
    _write_json(
        halts_dir / "official_halt_events.json",
        {
            "generated_at_utc": datetime.now(tz=UTC).isoformat(),
            "events": [asdict(e) for e in halt_events],
            "archived_evidence_manifest": ev_manifest,
        },
    )

    inv_obj = json.loads((inv_dir / "missing_candle_inventory.json").read_text(encoding="utf-8"))
    intervals_obj = json.loads((inv_dir / "missing_intervals.json").read_text(encoding="utf-8"))
    records = [MissingCandleRecord(**r) for r in inv_obj["records"]]
    intervals: List[Dict[str, Any]] = intervals_obj["intervals"]

    if client is None:
        _load_dotenv(dotenv_path)
        client = build_default_alpaca_client()
        if client is None:
            raise RuntimeError("Alpaca credentials missing; cannot perform SIP recovery verification")

    ckpt_store = IngestionCheckpointStore(str(ckpt_dir))

    # Load existing baseline 5m canonical bars for overlap verification & potential reconciliation
    symbols_present = sorted({r.symbol for r in records}) or cohort_symbols
    if not {r.symbol for r in records} <= set(cohort_symbols):
        raise ValueError(f"Inventory in {inv_dir} holds symbols outside the requested cohort: "
                         f"{sorted({r.symbol for r in records} - set(cohort_symbols))[:5]}")
    n_itv = len(intervals)
    _t0 = datetime.now(tz=UTC)
    existing_5m_by_sym, existing_5m_manifests = _load_existing_canonical_by_symbol(src_root, symbols_present)

    recovery_requests_log: List[Dict[str, Any]] = []
    trade_evidence_by_interval: Dict[str, Dict[str, Any]] = {}
    recovered_bars_by_sym_ts: Dict[str, Dict[datetime, Dict[str, Any]]] = defaultdict(dict)
    conflict_ts_by_sym: Dict[str, set[datetime]] = defaultdict(set)
    overlap_checks: List[Dict[str, Any]] = []

    for itv in intervals:
        itv_id = itv["interval_id"]
        sym = itv["symbol"]
        t0 = datetime.fromisoformat(itv["interval_start_utc"]).astimezone(UTC)
        t1 = datetime.fromisoformat(itv["interval_end_utc"]).astimezone(UTC)
        pad_start = t0 - timedelta(minutes=10)
        pad_end = t1 + timedelta(minutes=10)
        target_ts_set = {datetime.fromisoformat(x).astimezone(UTC) for x in itv["timestamps_utc"]}

        # A. Checkpointed selective /v2/stocks/bars query
        bar_ckpt_key = {"stage": "bars_recovery", "interval_id": itv_id}
        bar_ckpt = ckpt_store.load(bar_ckpt_key)
        raw_bar_gz_path = raw_bars_dir / f"{itv_id}.json.gz"
        raw_bar_meta_path = raw_bars_dir / f"{itv_id}.meta.json"

        if bar_ckpt is not None and raw_bar_gz_path.is_file() and raw_bar_meta_path.is_file():
            meta = json.loads(raw_bar_meta_path.read_text(encoding="utf-8"))
            raw_payload = json.loads(gzip.decompress(raw_bar_gz_path.read_bytes()).decode("utf-8"))
            bars_rows = raw_payload.get("bars", [])
        else:
            bars_rows, pages_f, pg_done, _toks = _fetch_paginated_alpaca_window(
                client,
                path="/v2/stocks/bars",
                payload_key="bars",
                symbol=sym,
                start_utc=pad_start,
                end_utc=pad_end,
                extra_params={"timeframe": "5Min", "adjustment": "raw"},
            )
            gz_sha, raw_sha = _write_gzip_json(raw_bar_gz_path, {"interval_id": itv_id, "symbol": sym, "bars": bars_rows})
            meta = {
                "interval_id": itv_id,
                "symbol": sym,
                "endpoint": "/v2/stocks/bars",
                "feed": "sip",
                "adjustment": "raw",
                "timeframe": "5Min",
                "requested_start_utc": pad_start.isoformat(),
                "requested_end_utc": pad_end.isoformat(),
                "pages_fetched": pages_f,
                "pagination_complete": pg_done,
                "returned_total_rows": len(bars_rows),
                "raw_gz_path": str(raw_bar_gz_path).replace("\\", "/"),
                "raw_gz_sha256": gz_sha,
                "raw_payload_sha256": raw_sha,
                "retrieved_at_utc": datetime.now(tz=UTC).isoformat(),
            }
            _write_json(raw_bar_meta_path, meta)
            ckpt_store.save(bar_ckpt_key, {"completed": True, "interval_id": itv_id, "meta_sha256": compute_file_sha256(str(raw_bar_meta_path))})

        # Reconcile returned bars against target missing timestamps AND overlapping context bars
        target_found = 0
        overlap_matched = 0
        overlap_mismatched = 0
        for row in bars_rows:
            ts_row = datetime.fromisoformat(str(row["t"]).replace("Z", "+00:00")).astimezone(UTC)
            norm_row = {
                "t": ts_row.isoformat(),
                "o": float(row["o"]),
                "h": float(row["h"]),
                "l": float(row["l"]),
                "c": float(row["c"]),
                "v": float(row["v"]),
                "n": int(row["n"]) if row.get("n") is not None else None,
                "vw": float(row["vw"]) if row.get("vw") is not None else None,
                "feed": "sip",
                "S": sym,
            }
            if ts_row in target_ts_set:
                prev_rec = recovered_bars_by_sym_ts[sym].get(ts_row)
                if prev_rec is not None and (
                    prev_rec["o"] != norm_row["o"]
                    or prev_rec["h"] != norm_row["h"]
                    or prev_rec["l"] != norm_row["l"]
                    or prev_rec["c"] != norm_row["c"]
                    or prev_rec["v"] != norm_row["v"]
                ):
                    conflict_ts_by_sym[sym].add(ts_row)
                else:
                    recovered_bars_by_sym_ts[sym][ts_row] = norm_row
                target_found += 1
            elif ts_row in existing_5m_by_sym.get(sym, {}):
                base_c = existing_5m_by_sym[sym][ts_row]
                same = (
                    abs(float(base_c.open) - float(norm_row["o"])) <= 1e-9
                    and abs(float(base_c.high) - float(norm_row["h"])) <= 1e-9
                    and abs(float(base_c.low) - float(norm_row["l"])) <= 1e-9
                    and abs(float(base_c.close) - float(norm_row["c"])) <= 1e-9
                    and abs(float(base_c.volume) - float(norm_row["v"])) <= 1e-9
                )
                if same:
                    overlap_matched += 1
                else:
                    overlap_mismatched += 1
                    overlap_checks.append(
                        {
                            "interval_id": itv_id,
                            "symbol": sym,
                            "timestamp_utc": ts_row.isoformat(),
                            "baseline": [float(base_c.open), float(base_c.high), float(base_c.low), float(base_c.close), float(base_c.volume)],
                            "requery": [norm_row["o"], norm_row["h"], norm_row["l"], norm_row["c"], norm_row["v"]],
                        }
                    )

        recovery_requests_log.append(
            {
                **meta,
                "target_missing_bars_requested": len(target_ts_set),
                "target_missing_bars_returned": target_found,
                "overlap_context_bars_matched": overlap_matched,
                "overlap_context_bars_mismatched": overlap_mismatched,
            }
        )

        # B. SIP trade evidence. Legacy (cohort 1, full_window_max_bars=None): the original probes below, unchanged.
        #    v2 (D1): one full-window query per interval <= full_window_max_bars bars, per-bar summaries, rules
        #    validated on present context bars, fingerprinted resumable archive (ml_data/pipeline/trade_evidence.py).
        if full_window_max_bars is None:
            # B. Checkpointed selective /v2/stocks/trades verification
            tr_ckpt_key = {"stage": "trades_evidence", "interval_id": itv_id}
            tr_ckpt = ckpt_store.load(tr_ckpt_key)
            tr_gz_path = trade_ev_dir / f"{itv_id}.json.gz"
            tr_meta_path = trade_ev_dir / f"{itv_id}.meta.json"

            if tr_ckpt is not None and tr_gz_path.is_file() and tr_meta_path.is_file():
                tr_summary = json.loads(tr_meta_path.read_text(encoding="utf-8"))
                cached_raw = json.loads(gzip.decompress(tr_gz_path.read_bytes()).decode("utf-8"))
                tr_summary.update(_analyze_sip_trades(cached_raw.get("trades", [])))
                _write_json(tr_meta_path, tr_summary)
            else:
                probe_windows = _interval_probe_windows(itv)
                all_probe_trades: List[Dict[str, Any]] = []
                window_details: List[Dict[str, Any]] = []
                for ws, we in probe_windows:
                    trs, pages_f, pg_done, _toks = _fetch_paginated_alpaca_window(
                        client,
                        path="/v2/stocks/trades",
                        payload_key="trades",
                        symbol=sym,
                        start_utc=ws,
                        end_utc=we,
                    )
                    all_probe_trades.extend(trs)
                    window_details.append(
                        {
                            "probe_start_utc": ws.isoformat(),
                            "probe_end_utc": we.isoformat(),
                            "pages_fetched": pages_f,
                            "pagination_complete": pg_done,
                            "trades_count": len(trs),
                        }
                    )
                analysis = _analyze_sip_trades(all_probe_trades)
                gz_sha, raw_sha = _write_gzip_json(
                    tr_gz_path,
                    {"interval_id": itv_id, "symbol": sym, "probe_windows": window_details, "trades": all_probe_trades},
                )
                tr_summary = {
                    "interval_id": itv_id,
                    "symbol": sym,
                    "trading_date": itv["trading_date"],
                    "bar_count": itv["bar_count"],
                    "full_window_covered": len(itv["timestamps_utc"]) <= 3,
                    "probe_windows": window_details,
                    **analysis,
                    "raw_gz_path": str(tr_gz_path).replace("\\", "/"),
                    "raw_gz_sha256": gz_sha,
                    "raw_payload_sha256": raw_sha,
                    "retrieved_at_utc": datetime.now(tz=UTC).isoformat(),
                }
                _write_json(tr_meta_path, tr_summary)
                ckpt_store.save(tr_ckpt_key, {"completed": True, "interval_id": itv_id, "meta_sha256": compute_file_sha256(str(tr_meta_path))})

        else:
            from .trade_evidence import collect_trade_evidence

            sym_bars = existing_5m_by_sym.get(sym, {})
            ctx = {ts.isoformat(): {"high": c.high, "low": c.low} for ts, c in sym_bars.items()
                   if pad_start - timedelta(minutes=5) <= ts < pad_end + timedelta(minutes=5)}
            sess_cal = USEquityCalendarAdapter(calendar_id=str(itv["exchange"]))
            tr_summary = collect_trade_evidence(
                client=client, interval=itv, out_dir=str(trade_ev_dir), context_bars=ctx,
                full_window_max_bars=int(full_window_max_bars), provider_host=str(getattr(client, "data_base_url", "")),
                session_of=sess_cal.classify_session,          # D3: regular-session context only
            )
            tr_ckpt = {"reused": tr_summary["reused"]} if tr_summary["reused"] else None
            trade_requests_total += int(tr_summary["requests_made"])
            if tr_summary.get("rejected_previous_evidence"):
                rejected_evidence.append({"interval_id": itv_id, "reason": tr_summary["rejected_previous_evidence"]})

        trade_evidence_by_interval[itv_id] = tr_summary
        if log is not None:
            done = len(trade_evidence_by_interval)
            log(f"[gap-recovery] {done}/{n_itv} {itv_id} bars_returned={target_found}/{len(target_ts_set)} "
                f"trades={tr_summary.get('total_trades')} ohlc_eligible={tr_summary.get('ohlc_eligible_count')} "
                f"cached={'yes' if bar_ckpt is not None and tr_ckpt is not None else 'no'} "
                f"trade_requests_total={trade_requests_total} "
                f"elapsed={(datetime.now(tz=UTC) - _t0).total_seconds():.0f}s")

    # Also store one 2022-01-26 control symbol (PG 20:05-20:10Z) proving Tape A worked for B..P while UNH/V/WMT/XOM dropped
    ctrl_meta_path = trade_ev_dir / "CONTROL_PG_2022-01-26_1505.meta.json"
    if not ctrl_meta_path.is_file():
        ctrl_trs, ctrl_pg, ctrl_done, _ = _fetch_paginated_alpaca_window(
            client,
            path="/v2/stocks/trades",
            payload_key="trades",
            symbol="PG",
            start_utc=datetime(2022, 1, 26, 20, 5, 0, tzinfo=UTC),
            end_utc=datetime(2022, 1, 26, 20, 10, 0, tzinfo=UTC),
        )
        ctrl_gz = trade_ev_dir / "CONTROL_PG_2022-01-26_1505.json.gz"
        gz_sha, raw_sha = _write_gzip_json(ctrl_gz, {"symbol": "PG", "trades": ctrl_trs})
        ctrl_summary = {
            "control": True,
            "symbol": "PG",
            "exchange": "XNYS",
            "window_utc": "2022-01-26T20:05:00Z..2022-01-26T20:10:00Z",
            "pages_fetched": ctrl_pg,
            "pagination_complete": ctrl_done,
            **_analyze_sip_trades(ctrl_trs),
            "raw_gz_path": str(ctrl_gz).replace("\\", "/"),
            "raw_gz_sha256": gz_sha,
            "raw_payload_sha256": raw_sha,
        }
        _write_json(ctrl_meta_path, ctrl_summary)
    else:
        ctrl_summary = json.loads(ctrl_meta_path.read_text(encoding="utf-8"))

    # Validate any recovered bars cleanly using existing canonical validator (measure_and_normalize_raw_bars)
    sec_master = load_security_master_artifacts(security_master_dir, verify_hashes=True)
    sec_by_sym = {s.current_ticker.upper(): s for s in sec_master.securities.values()}
    calendars = {
        "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
        "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
    }

    validated_recovered_by_sym_yr: Dict[Tuple[str, str], List[CanonicalCandle]] = defaultdict(list)
    validated_ts_by_sym: Dict[str, set[datetime]] = defaultdict(set)
    invalid_ts_by_sym: Dict[str, set[datetime]] = defaultdict(set)
    validation_records: List[Dict[str, Any]] = []

    for sym, ts_map in sorted(recovered_bars_by_sym_ts.items()):
        if not ts_map:
            continue
        sec = sec_by_sym[sym]
        cal = calendars[sec.exchange_mic]
        by_yr: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for ts_u, bar_dict in ts_map.items():
            if ts_u in conflict_ts_by_sym[sym]:
                continue
            by_yr[str(ts_u.year)].append(bar_dict)
        for yr_label, raw_dicts in sorted(by_yr.items()):
            ts_values = [datetime.fromisoformat(str(b["t"])).astimezone(UTC) for b in raw_dicts]
            min_ts = min(ts_values)
            max_ts = max(ts_values) + timedelta(minutes=5)
            q_rep, norm_candles, rejected = measure_and_normalize_raw_bars(
                raw_dicts,
                instrument_id=sec.instrument_id,
                symbol=sym,
                exchange=cal.calendar_id,
                expected_historical_tickers=(sym,),
                calendar=cal,
                requested_start_utc=min_ts,
                requested_end_utc=max_ts,
                provider="alpaca",
                feed="sip",
                timeframe="5m",
                dataset_version="v2",
                adjustment_mode="RAW",
                retrieval_run_id="gap_recovery_v1",
                source_snapshot_id=f"gap_recovery_{sym}_{yr_label}",
                require_verified_calendar=True,
            )
            for c in norm_candles:
                ts_u = c.timestamp_start_utc.astimezone(UTC)
                validated_ts_by_sym[sym].add(ts_u)
                validated_recovered_by_sym_yr[(sym, yr_label)].append(c)
            for rej in rejected:
                rej_idx = rej.get("index")
                if isinstance(rej_idx, int) and 0 <= rej_idx < len(ts_values):
                    invalid_ts_by_sym[sym].add(ts_values[rej_idx])
            validation_records.append(
                {
                    "symbol": sym,
                    "year": yr_label,
                    "candidate_bars": len(raw_dicts),
                    "valid_unique_bars": len(norm_candles),
                    "rejected_bars": len(rejected),
                    "invalid_ohlcv_count": q_rep.invalid_ohlcv_count,
                    "session_violation_count": q_rep.session_violation_count,
                    "feed_mismatch_count": q_rep.feed_mismatch_count,
                }
            )

    # Map each timestamp -> interval trade summary & final classification
    ts_to_interval_id: Dict[Tuple[str, str], str] = {}
    for itv in intervals:
        for ts_s in itv["timestamps_utc"]:
            ts_to_interval_id[(itv["symbol"], ts_s)] = itv["interval_id"]

    classified_rows: List[Dict[str, Any]] = []
    class_counts: Counter[str] = Counter()
    class_by_sym: Dict[str, Counter[str]] = defaultdict(Counter)
    class_by_year: Dict[str, Counter[str]] = defaultdict(Counter)
    class_by_exch: Dict[str, Counter[str]] = defaultdict(Counter)

    for rec in records:
        itv_id = ts_to_interval_id[(rec.symbol, rec.timestamp_start_utc)]
        tr_sum = trade_evidence_by_interval[itv_id]
        if "per_bar" in tr_sum:                    # v2 evidence: each bar classified from its own window
            from .trade_evidence import trade_summary_for_bar

            tr_sum = trade_summary_for_bar(tr_sum, rec.timestamp_start_utc)
        enum_cls, details = classify_missing_timestamp(
            rec,
            recovered_bars_by_ts=recovered_bars_by_sym_ts.get(rec.symbol, {}),
            conflict_timestamps=conflict_ts_by_sym.get(rec.symbol, set()),
            validated_recovered_ts=validated_ts_by_sym.get(rec.symbol, set()),
            invalid_recovered_ts=invalid_ts_by_sym.get(rec.symbol, set()),
            trade_summary=tr_sum,
            calendar=calendars[rec.exchange],
            halt_events=halt_events,
        )
        cls_name = enum_cls.value
        class_counts[cls_name] += 1
        class_by_sym[rec.symbol][cls_name] += 1
        class_by_year[str(rec.year)][cls_name] += 1
        class_by_exch[rec.exchange][cls_name] += 1
        classified_rows.append(
            {
                **asdict(rec),
                "interval_id": itv_id,
                "classification": cls_name,
                "evidence_details": details,
            }
        )

    # Reconcile versioned canonical & research datasets ONLY if valid bars were recovered
    total_recovered_valid = sum(len(v) for v in validated_recovered_by_sym_yr.values())
    reconciled_manifests: List[Dict[str, Any]] = []
    replay_checks: List[Dict[str, Any]] = []

    if total_recovered_valid > 0:
        can_root = out_root / "canonical"
        res_root = out_root / "research"
        for (sym, yr_label), new_candles in sorted(validated_recovered_by_sym_yr.items()):
            base_man = existing_5m_manifests[(sym, yr_label)]
            exch = calendars[sec_by_sym[sym].exchange_mic].calendar_id
            cal = calendars[exch]
            req_start = datetime.fromisoformat(base_man.requested_start_utc).astimezone(UTC)
            req_end = datetime.fromisoformat(base_man.requested_end_utc).astimezone(UTC)
            base_candles = [c for fp in base_man.file_paths for c in read_candles_parquet(fp)]
            merged_by_ts = {c.timestamp_start_utc.astimezone(UTC): c for c in base_candles}
            for nc in new_candles:
                merged_by_ts[nc.timestamp_start_utc.astimezone(UTC)] = nc
            merged_list = [
                CanonicalCandle(
                    **{
                        **c.__dict__,
                        "dataset_version": "v2",
                        "retrieval_run_id": "gap_recovery_v1",
                    }
                )
                for c in sorted(merged_by_ts.values(), key=lambda x: x.timestamp_start_utc)
            ]
            expected_ts = expected_us_session_timestamps(cal.inner, "5Min", req_start, req_end, require_verified=True)
            seen_merged = set(merged_by_ts.keys())
            missing_after = sum(1 for ts in expected_ts if ts not in seen_merged)

            can_store = CanonicalCandleStore(
                canonical_root=str(can_root / f"exchange={exch}"),
                manifest_root=str(can_root / "manifests"),
            )
            can_digest = _partition_content_hash(merged_list)
            can_man = can_store.write_partitioned(
                merged_list,
                dataset_id=base_man.dataset_id,
                dataset_version="v2",
                requested_start_utc=req_start,
                requested_end_utc=req_end,
                missing_timestamps_count=missing_after,
                duplicate_count=0,
                invalid_count=0,
                quality_summary={
                    **(base_man.quality_summary or {}),
                    "parent_manifest_id": f"{base_man.dataset_id}/{base_man.dataset_version}",
                    "recovered_bars_added": len(new_candles),
                    "missing_expected_bars": missing_after,
                    "content_digest": can_digest,
                },
                partition_granularity="month",
            )
            v2_path = str(can_root / "manifests" / base_man.dataset_id / "v2.json")
            verified_v2 = verify_manifest(v2_path)
            reloaded_v2 = sorted(
                (c for fp in verified_v2.file_paths for c in read_candles_parquet(fp)),
                key=lambda c: c.timestamp_start_utc,
            )
            reloaded_digest = _partition_content_hash(reloaded_v2)
            reconciled_manifests.append(
                {
                    "dataset_id": base_man.dataset_id,
                    "dataset_version": "v2",
                    "manifest_path": v2_path.replace("\\", "/"),
                    "manifest_sha256": compute_file_sha256(v2_path),
                    "baseline_rows": base_man.row_count,
                    "recovered_added": len(new_candles),
                    "new_row_count": can_man.row_count,
                    "missing_after_recovery": missing_after,
                    "content_digest": can_digest,
                }
            )
            reconciled_ca = apply_corporate_actions(
                merged_list,
                (),
                adjustment_mode=AdjustmentMode.RAW,
                as_of_utc=req_end,
                dataset_version="v2",
                has_complete_event_coverage=False,
            )
            r_store = CanonicalCandleStore(
                canonical_root=str(res_root / "feed=sip" / "adj=raw" / f"exchange={exch}"),
                manifest_root=str(res_root / "manifests"),
            )
            for tf in ("15m", "1h"):
                agg_c, agg_rep = aggregate_context_bars(reconciled_ca.candles, target_timeframe=tf, calendar=cal, partial_policy="MARK")
                ds_r = f"pilot_{sym.lower()}_{yr_label}_res_{tf}"
                r_store.write_partitioned(
                    agg_c,
                    dataset_id=ds_r,
                    dataset_version="v2",
                    requested_start_utc=req_start,
                    requested_end_utc=req_end,
                    missing_timestamps_count=0,
                    duplicate_count=0,
                    invalid_count=0,
                    quality_summary={
                        "parent_canonical_version": "v2",
                        "adjustment_mode": "raw",
                        "session_isolated": True,
                        "content_digest": agg_rep.aggregation_sha256,
                    },
                    partition_granularity="month",
                )
                r_path = str(res_root / "manifests" / ds_r / "v2.json")
                verify_manifest(r_path)
            replay_checks.append(
                {
                    "symbol": sym,
                    "year": yr_label,
                    "manifest_path": v2_path.replace("\\", "/"),
                    "reproducible": reloaded_digest == can_digest and len(reloaded_v2) == can_man.row_count,
                    "detail": f"v2_manifest_and_parquet_verified rows={len(reloaded_v2)}",
                    "dataset_version": "v2",
                }
            )
    else:
        # Audit-only verification: verify affected manifests + Parquet SHA-256 + content_digest in immutable baseline
        for (sym, yr_label), man in sorted(existing_5m_manifests.items()):
            if man.missing_timestamps_count > 0:
                m_path = src_root / "canonical" / "manifests" / man.dataset_id / f"{man.dataset_version}.json"
                verified = verify_manifest(str(m_path))
                reloaded = sorted(
                    (c for fp in verified.file_paths for c in read_candles_parquet(fp)),
                    key=lambda c: c.timestamp_start_utc,
                )
                actual_digest = _partition_content_hash(reloaded)
                expected_digest = (verified.quality_summary or {}).get("content_digest")
                ok_rep = len(reloaded) == verified.row_count and (expected_digest is None or actual_digest == expected_digest)
                replay_checks.append(
                    {
                        "symbol": sym,
                        "year": yr_label,
                        "manifest_path": str(m_path).replace("\\", "/"),
                        "reproducible": ok_rep,
                        "detail": f"baseline_manifest_sha256_and_digest_verified rows={len(reloaded)}",
                        "dataset_version": verified.dataset_version,
                    }
                )

    # Check baseline directory immutability AFTER recovery
    baseline_after = snapshot_directory_stats([source_pilot_dir, repairs_dir, ca_dir, cal_prov_dir])
    baseline_intact = baseline_snapshot == baseline_after
    _write_json(
        rep_dir / "baseline_directories_integrity_check.json",
        {"before": baseline_snapshot, "after": baseline_after, "all_unchanged": baseline_intact},
    )

    # Generate all required reports cleanly
    _write_all_reports(
        rep_dir=rep_dir,
        inv_dir=inv_dir,
        records=records,
        intervals=intervals,
        classified_rows=classified_rows,
        class_counts=class_counts,
        class_by_sym=class_by_sym,
        class_by_year=class_by_year,
        class_by_exch=class_by_exch,
        halt_events=halt_events,
        ev_manifest=ev_manifest,
        recovery_requests_log=recovery_requests_log,
        overlap_checks=overlap_checks,
        trade_evidence_by_interval=trade_evidence_by_interval,
        ctrl_summary=ctrl_summary,
        validation_records=validation_records,
        total_recovered_valid=total_recovered_valid,
        reconciled_manifests=reconciled_manifests,
        replay_checks=replay_checks,
        baseline_intact=baseline_intact,
        baseline_after=baseline_after,
        source_pilot_dir=source_pilot_dir,
    )

    return {
        "total_missing_bars": len(records),
        "total_intervals_checked": len(intervals),
        "classification_counts": {e.value: class_counts.get(e.value, 0) for e in GapClassification},
        "recovered_valid_bars": total_recovered_valid,
        "overlap_mismatches": len(overlap_checks),
        "baseline_directories_intact": baseline_intact,
        "dataset_update_status": "VERSIONED_V2_BUILT" if total_recovered_valid > 0 else "AUDIT_ONLY_NO_RECOVERABLE_BARS",
        "trade_evidence_policy": ("legacy-3-slice" if full_window_max_bars is None else f"v2-full-window<={full_window_max_bars}"),
        "trade_requests_made_this_run": trade_requests_total,
        "rejected_previous_evidence": rejected_evidence,
    }


def _write_all_reports(
    *,
    rep_dir: Path,
    inv_dir: Path,
    records: Sequence[MissingCandleRecord],
    intervals: Sequence[Dict[str, Any]],
    classified_rows: Sequence[Dict[str, Any]],
    class_counts: Counter[str],
    class_by_sym: Dict[str, Counter[str]],
    class_by_year: Dict[str, Counter[str]],
    class_by_exch: Dict[str, Counter[str]],
    halt_events: Sequence[OfficialHaltEvent],
    ev_manifest: Any,
    recovery_requests_log: Sequence[Dict[str, Any]],
    overlap_checks: Sequence[Dict[str, Any]],
    trade_evidence_by_interval: Dict[str, Dict[str, Any]],
    ctrl_summary: Dict[str, Any],
    validation_records: Sequence[Dict[str, Any]],
    total_recovered_valid: int,
    reconciled_manifests: Sequence[Dict[str, Any]],
    replay_checks: Sequence[Dict[str, Any]],
    baseline_intact: bool,
    baseline_after: Dict[str, Any],
    source_pilot_dir: str = DEFAULT_SOURCE_PILOT_DIR,
) -> None:
    total = len(records)
    _write_json(
        rep_dir / "missing_candle_inventory_report.json",
        {
            "pipeline_version": GAP_RECOVERY_PIPELINE_VERSION,
            "total_missing_bars": total,
            "interval_count": len(intervals),
            "inventory_json_sha256": compute_file_sha256(str(inv_dir / "missing_candle_inventory.json")),
            "inventory_csv_sha256": compute_file_sha256(str(inv_dir / "missing_candle_inventory.csv")),
            "by_year": json.loads((inv_dir / "missing_by_year.json").read_text(encoding="utf-8")),
            "by_exchange": json.loads((inv_dir / "missing_by_exchange.json").read_text(encoding="utf-8")),
            "by_symbol": json.loads((inv_dir / "missing_by_symbol.json").read_text(encoding="utf-8")),
        },
    )

    _write_json(
        rep_dir / "gap_classification_summary.json",
        {
            "total_missing_bars": total,
            "counts": {e.value: class_counts.get(e.value, 0) for e in GapClassification},
            "percentages": {e.value: round((class_counts.get(e.value, 0) / total) * 100.0, 4) if total else 0.0 for e in GapClassification},
            "by_exchange": {k: dict(sorted(v.items())) for k, v in sorted(class_by_exch.items())},
            "by_year": {k: dict(sorted(v.items())) for k, v in sorted(class_by_year.items())},
            "by_symbol": {k: dict(sorted(v.items())) for k, v in sorted(class_by_sym.items())},
        },
    )
    _write_json(rep_dir / "gap_classification_detailed.json", {"total": total, "records": classified_rows})

    mwcb_rows = [r for r in classified_rows if r["classification"] == GapClassification.VERIFIED_MARKET_WIDE_HALT.value]
    _write_json(
        rep_dir / "market_wide_halt_verification.json",
        {
            "total_bars_verified": len(mwcb_rows),
            "events": [asdict(e) for e in halt_events if e.event_type == "MWCB"],
            "archived_evidence": ev_manifest,
            "bars": mwcb_rows,
        },
    )

    sym_halt_rows = [r for r in classified_rows if r["classification"] == GapClassification.VERIFIED_SYMBOL_SPECIFIC_HALT.value]
    _write_json(
        rep_dir / "symbol_specific_halt_verification.json",
        {
            "total_bars_verified": len(sym_halt_rows),
            "events": [asdict(e) for e in halt_events if e.event_type == "SYMBOL_SPECIFIC_HALT"],
            "archived_evidence": ev_manifest,
            "bars": sym_halt_rows,
        },
    )

    _write_json(
        rep_dir / "alpaca_recovery_requests.json",
        {
            "total_intervals_queried": len(recovery_requests_log),
            "total_target_bars_requested": sum(r["target_missing_bars_requested"] for r in recovery_requests_log),
            "total_target_bars_returned": sum(r["target_missing_bars_returned"] for r in recovery_requests_log),
            "total_overlap_bars_matched": sum(r["overlap_context_bars_matched"] for r in recovery_requests_log),
            "total_overlap_bars_mismatched": len(overlap_checks),
            "overlap_mismatches": list(overlap_checks),
            "requests": list(recovery_requests_log),
        },
    )

    _write_json(
        rep_dir / "trade_evidence_report.json",
        {
            "total_intervals_probed": len(trade_evidence_by_interval),
            "control_tape_a_2022_01_26": ctrl_summary,
            "odd_lot_no_ohlc_intervals": [v for v in trade_evidence_by_interval.values() if v.get("all_trades_bar_ineligible")],
            "intervals": [trade_evidence_by_interval[k] for k in sorted(trade_evidence_by_interval.keys())],
        },
    )

    _write_json(
        rep_dir / "recovered_bars_validation.json",
        {
            "recovered_valid_bars": total_recovered_valid,
            "conflict_count": class_counts.get(GapClassification.CONFLICTING_SOURCE_DATA.value, 0),
            "overlap_mismatches": list(overlap_checks),
            "per_symbol_year": list(validation_records),
        },
    )

    _write_json(
        rep_dir / "reconciled_dataset_manifest_index.json",
        {
            "dataset_update_status": "VERSIONED_V2_BUILT" if total_recovered_valid > 0 else "AUDIT_ONLY_NO_RECOVERABLE_BARS",
            "new_canonical_version_created": total_recovered_valid > 0,
            "immutable_baseline_canonical_dir": source_pilot_dir,
            "immutable_repaired_1h_dir": DEFAULT_REPAIRS_DIR,
            "reconciled_manifests": list(reconciled_manifests),
        },
    )

    residual_rows = [
        r for r in classified_rows if r["classification"] != GapClassification.RECOVERED_FROM_ALPACA.value
    ]
    _write_json(
        rep_dir / "residual_gaps_report.json",
        {
            "total_residual_bars": len(residual_rows),
            "counts_by_classification": {e.value: class_counts.get(e.value, 0) for e in GapClassification if e != GapClassification.RECOVERED_FROM_ALPACA},
            "downstream_handling_policy": residual_policy(classified_rows),
            "residual_intervals": [
                {
                    **itv,
                    "classification": next(
                        r["classification"] for r in classified_rows if r["interval_id"] == itv["interval_id"]
                    ),
                }
                for itv in intervals
            ],
        },
    )

    _write_json(
        rep_dir / "corporate_actions_lineage_report.json",
        {
            "corporate_actions_dir": DEFAULT_CA_DIR,
            "corporate_actions_dir_modified": False,
            "base_canonical_version_consumed": "v1",
            "new_canonical_version_created": total_recovered_valid > 0,
            "rebuild_required": total_recovered_valid > 0,
            "status": (
                "REBUILD_RECOMMENDED_FOR_V2_CANONICAL"
                if total_recovered_valid > 0
                else "VALID_AS_IS_NO_NEW_CANONICAL_BARS_RECOVERED"
            ),
        },
    )

    _write_json(
        rep_dir / "recovery_replay_verification.json",
        {
            "total_manifests_replayed": len(replay_checks),
            "all_reproducible": all(r["reproducible"] for r in replay_checks),
            "checks": list(replay_checks),
        },
    )

    # Human-readable executive Markdown report: every sentence and table from this cohort's own rows
    (rep_dir / "phase1_priority4_gap_recovery_report.md").write_text(
        render_gap_recovery_markdown(
            title="Phase 1 Priority 4: Historical 5-Minute Missing Candle Investigation & Recovery",
            cohort_label=Path(source_pilot_dir).name, source_pilot_dir=source_pilot_dir, rows=classified_rows,
            interval_count=len(intervals), baseline_after=baseline_after, baseline_intact=baseline_intact,
            notes=[f"Recovered from Alpaca re-query: {class_counts.get(GapClassification.RECOVERED_FROM_ALPACA.value, 0)}; "
                   f"conflicting source data: {class_counts.get(GapClassification.CONFLICTING_SOURCE_DATA.value, 0)}."]),
        encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 1 Priority 4: Missing Candle Investigation & Recovery")
    parser.add_argument("--stage", choices=("inventory", "all"), default="all")
    parser.add_argument("--source-pilot-dir", default=DEFAULT_SOURCE_PILOT_DIR)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--cohort", default=None, help="pilot cohort id (cohort1 / cohort2): sets its symbols")
    parser.add_argument("--symbols", nargs="*", default=None, help="explicit symbols (overrides --cohort)")
    parser.add_argument("--full-window-max-bars", type=int, default=None,
                        help="v2 trade evidence: one full-window query for intervals up to N bars (default: 15 for any "
                             "source other than the first cohort, whose legacy probes are kept)")
    args = parser.parse_args(argv)
    symbols: Optional[List[str]] = None
    if args.cohort is not None:
        from .pilot_sip import PILOT_COHORTS

        if args.cohort not in PILOT_COHORTS:
            parser.error(f"unknown --cohort {args.cohort!r} (known: {sorted(PILOT_COHORTS)})")
        symbols = list(PILOT_COHORTS[args.cohort].symbols)
    if args.symbols:
        symbols = [s.upper() for s in args.symbols]
    check_gap_recovery_output_dir(args.source_pilot_dir, args.output_dir)
    if args.stage == "inventory":
        res = build_missing_candle_inventory(
            source_pilot_dir=args.source_pilot_dir,
            output_dir=args.output_dir,
            symbols=symbols if symbols is not None else PILOT_SYMBOLS_20,
        )
    else:
        res = run_recovery_and_audit(
            source_pilot_dir=args.source_pilot_dir,
            output_dir=args.output_dir,
            symbols=symbols,
            log=lambda m: print(m, flush=True),
            full_window_max_bars=args.full_window_max_bars,
        )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
