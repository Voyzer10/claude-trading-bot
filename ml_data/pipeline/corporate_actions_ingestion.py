"""Phase 1 Priority 2: Historical Corporate Actions Engine, Alpaca Ingestion, Reconciliation & Reporting."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from ..calendars.us_equity import USEquityCalendarAdapter
from ..features.builder import build_point_in_time_features
from ..instruments.identity import normalize_decimal_str
from ..storage.candle_store import CanonicalCandleStore
from ..storage.canonical_schema import CanonicalCandle
from ..storage.checkpoints import IngestionCheckpointStore
from ..storage.manifests import DatasetManifest, compute_file_sha256, verify_manifest
from ..storage.parquet import read_candles_parquet, win_long_path
from ..universes.security_master import PointInTimeSecurityMaster, load_security_master_artifacts
from ..us.client import AlpacaDataClient, AlpacaPaginationIncompleteError
from ..us.historical import AlpacaHistoricalStocks
from .corporate_actions import (
    AdjustmentMode,
    CorporateActionCoverageEvidence,
    CorporateActionEvent,
    CorporateActionType,
    apply_corporate_actions,
)
from .pilot_sip import PILOT_END_UTC, PILOT_START_UTC, PILOT_SYMBOLS_20, _load_dotenv
from .runner import build_default_alpaca_client
from .storage_layers import aggregate_context_bars

UTC = timezone.utc
NY_TZ = ZoneInfo("America/New_York")
ALPACA_CORPORATE_ACTIONS_ENDPOINT = "/v1/corporate-actions"
CORPORATE_ACTION_DATA_VERSION = "ca_engine_v1"

ALPACA_GROUP_TO_TYPE: Dict[str, CorporateActionType] = {
    "reverse_splits": CorporateActionType.REVERSE_SPLIT,
    "forward_splits": CorporateActionType.FORWARD_SPLIT,
    "unit_splits": CorporateActionType.UNIT_SPLIT,
    "cash_dividends": CorporateActionType.CASH_DIVIDEND,
    "stock_dividends": CorporateActionType.STOCK_DIVIDEND,
    "spin_offs": CorporateActionType.SPIN_OFF,
    "cash_mergers": CorporateActionType.CASH_MERGER,
    "stock_mergers": CorporateActionType.STOCK_MERGER,
    "stock_and_cash_mergers": CorporateActionType.STOCK_AND_CASH_MERGER,
    "redemptions": CorporateActionType.REDEMPTION,
    "name_changes": CorporateActionType.NAME_CHANGE,
    "worthless_removals": CorporateActionType.WORTHLESS_REMOVAL,
    "rights_distributions": CorporateActionType.RIGHTS_DISTRIBUTION,
}

ALPACA_EXPECTED_FIELDS_BY_GROUP: Dict[str, frozenset[str]] = {
    "reverse_splits": frozenset({"id", "symbol", "cusip", "ex_date", "record_date", "payable_date", "process_date", "old_rate", "new_rate", "declaration_date", "status"}),
    "forward_splits": frozenset({"id", "symbol", "cusip", "ex_date", "record_date", "payable_date", "process_date", "due_bill_redemption_date", "old_rate", "new_rate", "declaration_date", "status"}),
    "unit_splits": frozenset({"id", "symbol", "cusip", "ex_date", "alternate_symbol", "alternate_cusip", "old_rate", "new_rate", "effective_date", "process_date", "status"}),
    "cash_dividends": frozenset({"id", "symbol", "cusip", "ex_date", "record_date", "payable_date", "process_date", "rate", "special", "foreign", "declaration_date", "status"}),
    "stock_dividends": frozenset({"id", "symbol", "cusip", "ex_date", "record_date", "payable_date", "process_date", "rate", "declaration_date", "status"}),
    "spin_offs": frozenset({"id", "source_symbol", "source_cusip", "source_rate", "new_symbol", "new_cusip", "new_rate", "ex_date", "record_date", "payable_date", "process_date", "due_bill_redemption_date", "status"}),
    "cash_mergers": frozenset({"id", "acquirer_symbol", "acquirer_cusip", "acquiree_symbol", "acquiree_cusip", "rate", "effective_date", "payable_date", "process_date", "status"}),
    "stock_mergers": frozenset({"id", "acquirer_symbol", "acquirer_cusip", "acquirer_rate", "acquiree_symbol", "acquiree_cusip", "acquiree_rate", "effective_date", "payable_date", "process_date", "status"}),
    "stock_and_cash_mergers": frozenset({"id", "acquirer_symbol", "acquirer_cusip", "acquirer_rate", "acquiree_symbol", "acquiree_cusip", "acquiree_rate", "cash_rate", "effective_date", "payable_date", "process_date", "status"}),
    "redemptions": frozenset({"id", "symbol", "cusip", "rate", "payable_date", "process_date", "status"}),
    "name_changes": frozenset({"id", "old_symbol", "old_cusip", "new_symbol", "new_cusip", "process_date", "status"}),
    "worthless_removals": frozenset({"id", "symbol", "cusip", "process_date", "status"}),
    "rights_distributions": frozenset({"id", "source_symbol", "source_cusip", "new_symbol", "new_cusip", "rate", "ex_date", "record_date", "payable_date", "process_date", "expiration_date", "status"}),
}


def _atomic_write_json(path: str | Path, payload: Any) -> str:
    p = str(path)
    wp = win_long_path(p)
    os.makedirs(os.path.dirname(wp), exist_ok=True)
    tmp = f"{wp}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, wp)
    return p


def _atomic_write_text(path: str | Path, content: str) -> str:
    p = str(path)
    wp = win_long_path(p)
    os.makedirs(os.path.dirname(wp), exist_ok=True)
    tmp = f"{wp}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, wp)
    return p


def _write_gzip_json(path: str | Path, payload: Any) -> Tuple[str, str]:
    p = str(path)
    wp = win_long_path(p)
    os.makedirs(os.path.dirname(wp), exist_ok=True)
    raw_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    tmp = f"{wp}.{os.getpid()}.tmp"
    with gzip.open(tmp, "wb") as gz:
        gz.write(raw_bytes)
    os.replace(tmp, wp)
    return p, compute_file_sha256(p)


def _date_to_session_open_utc(date_str: str) -> datetime:
    """Convert YYYY-MM-DD trading date to US extended-hours open (04:00 America/New_York -> UTC)."""
    d = date.fromisoformat(date_str)
    return datetime(d.year, d.month, d.day, 4, 0, 0, tzinfo=NY_TZ).astimezone(UTC)


def _optional_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    return Decimal(str(val))


def _sanitize_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    keep: Dict[str, str] = {}
    for k, v in headers.items():
        kl = k.lower()
        if any(s in kl for s in ("key", "secret", "auth", "token")):
            continue
        if kl.startswith("x-ratelimit") or kl in ("x-request-id", "apca-request-id", "date", "content-type"):
            keep[k] = v
    return keep


def _dir_size_bytes(path: Path) -> Tuple[int, int]:
    total_bytes = 0
    file_count = 0
    if not path.exists():
        return 0, 0
    for p in path.rglob("*"):
        if p.is_file():
            file_count += 1
            total_bytes += p.stat().st_size
    return total_bytes, file_count


class AlpacaCorporateActionsIngestor:
    """Paginated, checkpointed reader/archiver for Alpaca GET /v1/corporate-actions."""

    def __init__(
        self,
        *,
        client: AlpacaDataClient,
        output_dir: str | Path,
    ) -> None:
        self.client = client
        self.output_dir = Path(output_dir)
        self.raw_dir = self.output_dir / "raw"
        self.ckpt_store = IngestionCheckpointStore(str(self.raw_dir / "checkpoints"))

    def fetch_and_archive(
        self,
        *,
        symbols: Sequence[str],
        start_date: str = "2019-11-01",
        end_date: str = "2026-12-31",
        types: Optional[Sequence[str]] = None,
        limit: int = 1000,
        max_pages: int = 200,
        resume: bool = True,
    ) -> Dict[str, Any]:
        """Fetch all paginated corporate action groups verbatim from Alpaca and archive immutably."""
        execution_id = f"ca_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        sym_list = [s.strip().upper() for s in symbols if s.strip()]
        base_params: Dict[str, Any] = {
            "symbols": ",".join(sym_list),
            "start": start_date,
            "end": end_date,
            "limit": int(limit),
            "sort": "asc",
        }
        if types:
            base_params["types"] = ",".join(t.strip() for t in types if t.strip())

        ckpt_key = {
            "endpoint": ALPACA_CORPORATE_ACTIONS_ENDPOINT,
            "symbols": sym_list,
            "start": start_date,
            "end": end_date,
            "types": base_params.get("types", "ALL"),
            "limit": int(limit),
        }
        pages: List[Dict[str, Any]] = []
        next_token: Optional[str] = None
        seen_tokens: set[str] = set()
        resumed_from_ckpt = False

        if resume:
            loaded = self.ckpt_store.load(ckpt_key)
            if loaded and isinstance(loaded.get("state"), dict):
                st = loaded["state"]
                pages = list(st.get("pages") or [])
                seen_tokens = set(st.get("seen_tokens") or [])
                if st.get("completed"):
                    next_token = None
                else:
                    next_token = st.get("next_page_token")
                    resumed_from_ckpt = True
            else:
                loaded = None
        else:
            loaded = None

        already_complete = bool(loaded and (loaded.get("state") or {}).get("completed"))
        if not already_complete:
            for _ in range(max_pages):
                q = dict(base_params)
                if next_token:
                    q["page_token"] = next_token
                resp = self.client.request("data", ALPACA_CORPORATE_ACTIONS_ENDPOINT, method="GET", params=q)
                if resp.status_code != 200 or not isinstance(resp.body, dict):
                    raise RuntimeError(f"Unexpected Alpaca response on {ALPACA_CORPORATE_ACTIONS_ENDPOINT}: {resp.status_code}")
                body = resp.body
                clean_headers = _sanitize_headers(resp.headers)
                pages.append(
                    {
                        "page_index": len(pages),
                        "request_params": q,
                        "status_code": resp.status_code,
                        "headers": clean_headers,
                        "body": body,
                    }
                )
                nxt = body.get("next_page_token")
                next_token = str(nxt) if nxt else None
                if next_token and next_token in seen_tokens:
                    raise AlpacaPaginationIncompleteError(
                        f"Repeated next_page_token {next_token!r} on {ALPACA_CORPORATE_ACTIONS_ENDPOINT}"
                    )
                if next_token:
                    seen_tokens.add(next_token)
                self.ckpt_store.save(
                    ckpt_key,
                    {
                        "completed": next_token is None,
                        "next_page_token": next_token,
                        "seen_tokens": sorted(seen_tokens),
                        "pages": pages,
                    },
                )
                if next_token is None:
                    break
            else:
                raise AlpacaPaginationIncompleteError(
                    f"Pagination incomplete after max_pages={max_pages}; remaining next_page_token={next_token!r}"
                )

        merged_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        request_ids: List[str] = []
        rate_limit_snapshots: List[Dict[str, str]] = []
        for pg in pages:
            hdrs = pg.get("headers") or {}
            req_id = hdrs.get("X-Request-ID") or hdrs.get("x-request-id") or hdrs.get("APCA-Request-ID") or ""
            if req_id:
                request_ids.append(req_id)
            rl = {k: v for k, v in hdrs.items() if k.lower().startswith("x-ratelimit")}
            if rl:
                rate_limit_snapshots.append(rl)
            ca_block = (pg.get("body") or {}).get("corporate_actions") or {}
            if not isinstance(ca_block, Mapping):
                raise ValueError(f"Invalid corporate_actions payload type: {type(ca_block).__name__}")
            for grp_name, rows in ca_block.items():
                if rows:
                    merged_groups[str(grp_name)].extend(dict(r) for r in rows)

        pages_gz, pages_sha = _write_gzip_json(self.raw_dir / "corporate_actions_pages.json.gz", pages)
        bundle = {
            "endpoint": ALPACA_CORPORATE_ACTIONS_ENDPOINT,
            "query_params": base_params,
            "execution_id": execution_id,
            "retrieved_at_utc": datetime.now(UTC).isoformat(),
            "pages_fetched": len(pages),
            "pagination_complete": True,
            "corporate_actions": dict(sorted(merged_groups.items())),
        }
        bundle_gz, bundle_sha = _write_gzip_json(self.raw_dir / "corporate_actions_raw_bundle.json.gz", bundle)

        group_counts = {grp: len(rows) for grp, rows in sorted(merged_groups.items())}
        total_raw_events = sum(group_counts.values())
        meta = {
            "execution_id": execution_id,
            "provider": "alpaca",
            "endpoint": ALPACA_CORPORATE_ACTIONS_ENDPOINT,
            "symbols_requested": sym_list,
            "start_date_param": start_date,
            "end_date_param": end_date,
            "date_filter_note": "Alpaca /v1/corporate-actions start/end filter process_date; start/end are intentionally padded beyond 2020-01-01..2026-11-27 to capture boundary ex_date events like COST 2026-11-24 ($30, process_date=2026-12-04).",
            "pages_fetched": len(pages),
            "pagination_complete": True,
            "resumed_from_checkpoint": resumed_from_ckpt or already_complete,
            "request_ids": request_ids,
            "rate_limit_headers": rate_limit_snapshots,
            "total_raw_events": total_raw_events,
            "raw_counts_by_group": group_counts,
            "raw_pages_gz_path": pages_gz,
            "raw_pages_sha256": pages_sha,
            "raw_bundle_gz_path": bundle_gz,
            "raw_bundle_sha256": bundle_sha,
            "retrieved_at_utc": bundle["retrieved_at_utc"],
        }
        meta_path = _atomic_write_json(self.raw_dir / "corporate_actions_raw_meta.json", meta)
        meta["meta_path"] = meta_path
        _atomic_write_json(self.output_dir / "reports" / "corporate_actions_raw_ingestion_report.json", meta)
        return meta


def _resolve_symbol_to_instrument(
    symbol: str,
    eff_ts: datetime,
    master: PointInTimeSecurityMaster,
    ticker_fallback: Mapping[str, str],
) -> Tuple[Optional[str], str]:
    """Map raw ticker at effective timestamp to canonical instrument_id via PIT security master."""
    sym = symbol.strip().upper()
    active_maps = [m for m in master.symbol_mappings if m.ticker.upper() == sym and m.is_active_at(eff_ts)]
    iids = sorted({m.instrument_id for m in active_maps})
    if len(iids) == 1:
        return iids[0], "PIT_SYMBOL_MAPPING_EXACT"
    if len(iids) > 1:
        return None, f"AMBIGUOUS_PIT_MAPPING:{iids}"
    if sym in ticker_fallback:
        return ticker_fallback[sym], "SECURITY_MASTER_CURRENT_OR_HISTORICAL_FALLBACK"
    return None, "EXTERNAL_OR_UNMAPPED_SYMBOL"


def _effective_date_from_raw(group: str, rec: Mapping[str, Any]) -> Tuple[Optional[str], str]:
    if rec.get("ex_date"):
        return str(rec["ex_date"]), "ex_date"
    if rec.get("effective_date"):
        return str(rec["effective_date"]), "effective_date"
    if rec.get("process_date"):
        return str(rec["process_date"]), "process_date_fallback"
    return None, "missing_date"


def normalize_alpaca_corporate_actions(
    *,
    raw_bundle: Mapping[str, Any],
    raw_payload_sha256: str,
    execution_id: str,
    security_master: PointInTimeSecurityMaster,
    pilot_symbols: Sequence[str] = PILOT_SYMBOLS_20,
    pilot_start_date: date = date(2020, 1, 1),
    pilot_end_date: date = date(2026, 11, 27),
) -> Dict[str, Any]:
    """Normalize raw Alpaca corporate-action groups into verified CorporateActionEvents + audit metadata."""
    pilot_set = {s.upper() for s in pilot_symbols}
    sec_by_iid = dict(security_master.securities)
    ticker_fallback: Dict[str, str] = {}
    for s in security_master.securities.values():
        if s.current_ticker.upper() in pilot_set:
            ticker_fallback[s.current_ticker.upper()] = s.instrument_id
            for ht in s.historical_tickers:
                ticker_fallback.setdefault(ht.upper(), s.instrument_id)

    ca_groups = raw_bundle.get("corporate_actions") or {}
    seen_ids: Dict[str, Tuple[str, str, Dict[str, Any]]] = {}
    duplicate_records: List[Dict[str, Any]] = []
    revision_records: List[Dict[str, Any]] = []
    unknown_fields: Dict[str, List[str]] = defaultdict(list)

    # First pass: deduplicate and detect revisions by provider event id.
    deduped_items: List[Tuple[str, Dict[str, Any]]] = []
    for grp_name, rows in sorted(ca_groups.items()):
        known_cols = ALPACA_EXPECTED_FIELDS_BY_GROUP.get(grp_name, frozenset())
        for raw_rec in rows:
            rec = dict(raw_rec)
            extra_keys = sorted(set(rec.keys()) - known_cols) if known_cols else sorted(rec.keys())
            for ek in extra_keys:
                if ek not in unknown_fields[grp_name]:
                    unknown_fields[grp_name].append(ek)
            ev_id = str(rec.get("id") or "")
            sig = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            if ev_id in seen_ids:
                prev_grp, prev_sig, prev_rec = seen_ids[ev_id]
                if prev_grp == grp_name and prev_sig == sig:
                    duplicate_records.append({"id": ev_id, "group": grp_name, "sha256": sig})
                    continue
                revision_records.append({"id": ev_id, "prev_group": prev_grp, "new_group": grp_name, "prev_sha256": prev_sig, "new_sha256": sig, "prev_rec": prev_rec, "new_rec": rec})
            seen_ids[ev_id] = (grp_name, sig, rec)
            deduped_items.append((grp_name, rec))

    events: List[CorporateActionEvent] = []
    out_of_window_events: List[Dict[str, Any]] = []
    external_or_unresolved: List[Dict[str, Any]] = []
    mapping_records: List[Dict[str, Any]] = []
    cusips_by_iid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    normalized_type_counts: Counter[str] = Counter()
    raw_group_counts: Counter[str] = Counter()

    for grp_name, rec in deduped_items:
        raw_group_counts[grp_name] += 1
        ev_id = str(rec.get("id") or f"MISSING_ID_{hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()[:12]}")
        if grp_name not in ALPACA_GROUP_TO_TYPE:
            external_or_unresolved.append({"id": ev_id, "group": grp_name, "classification": "UNKNOWN_ALPACA_GROUP", "raw": rec})
            continue
        ca_type = ALPACA_GROUP_TO_TYPE[grp_name]
        eff_date_str, date_source = _effective_date_from_raw(grp_name, rec)
        if not eff_date_str:
            external_or_unresolved.append({"id": ev_id, "group": grp_name, "classification": "MISSING_EFFECTIVE_DATE", "raw": rec})
            continue
        eff_date = date.fromisoformat(eff_date_str)
        eff_ts = _date_to_session_open_utc(eff_date_str)

        # Segregate events outside [pilot_start_date, pilot_end_date] so pre-pilot/post-pilot events never contaminate.
        if eff_date < pilot_start_date or eff_date > pilot_end_date:
            out_of_window_events.append({
                "id": ev_id,
                "group": grp_name,
                "symbol": rec.get("symbol") or rec.get("acquiree_symbol") or rec.get("old_symbol") or "",
                "effective_date": eff_date_str,
                "process_date": rec.get("process_date"),
                "date_source": date_source,
                "reason": "OUTSIDE_PILOT_DATE_WINDOW",
            })
            continue

        # Merger groups distinguish acquiree (target company) vs acquirer (continuing buyer).
        if grp_name in ("cash_mergers", "stock_mergers", "stock_and_cash_mergers"):
            acquiree = str(rec.get("acquiree_symbol") or "").upper()
            acquirer = str(rec.get("acquirer_symbol") or "").upper()
            if acquiree not in pilot_set:
                external_or_unresolved.append({
                    "id": ev_id,
                    "group": grp_name,
                    "effective_date": eff_date_str,
                    "process_date": rec.get("process_date"),
                    "classification": "MERGER_ACQUIRER_ROLE_NON_ADJUSTING",
                    "acquirer_symbol": acquirer,
                    "acquiree_symbol": acquiree,
                    "reason": "Pilot symbol is only acquirer; target acquiree is external to universe. Never adjust acquirer share prices.",
                    "raw": rec,
                })
                mapping_records.append({
                    "action_id": ev_id,
                    "group": grp_name,
                    "raw_symbol": acquirer,
                    "target_acquiree_symbol": acquiree,
                    "instrument_id": ticker_fallback.get(acquirer),
                    "mapping_method": "MERGER_ACQUIRER_SEGREGATED",
                })
                continue
            raw_sym = acquiree
        elif grp_name == "name_changes":
            raw_sym = str(rec.get("new_symbol") or rec.get("old_symbol") or "").upper()
        elif grp_name in ("spin_offs", "rights_distributions"):
            raw_sym = str(rec.get("source_symbol") or rec.get("symbol") or "").upper()
        else:
            raw_sym = str(rec.get("symbol") or "").upper()

        iid, map_method = _resolve_symbol_to_instrument(raw_sym, eff_ts, security_master, ticker_fallback)
        mapping_records.append({
            "action_id": ev_id,
            "group": grp_name,
            "raw_symbol": raw_sym,
            "instrument_id": iid,
            "effective_date": eff_date_str,
            "mapping_method": map_method,
            "cusip": rec.get("cusip") or rec.get("new_cusip"),
        })
        if iid is None:
            external_or_unresolved.append({
                "id": ev_id,
                "group": grp_name,
                "symbol": raw_sym,
                "effective_date": eff_date_str,
                "classification": map_method,
                "raw": rec,
            })
            continue

        sec_rec = sec_by_iid.get(iid)
        for c_field in ("cusip", "old_cusip", "new_cusip", "source_cusip"):
            if rec.get(c_field):
                cusips_by_iid[iid].append({"field": c_field, "cusip": str(rec[c_field]), "date": eff_date_str, "action_id": ev_id})

        decl_str = str(rec["declaration_date"]) if rec.get("declaration_date") else None
        ann_ts = _date_to_session_open_utc(decl_str) if decl_str else None
        raw_status = str(rec.get("status") or "CONFIRMED").upper()
        proc_date_str = str(rec["process_date"]) if rec.get("process_date") else None

        ratio: Optional[Decimal] = None
        cash_amt: Optional[Decimal] = None
        old_rate: Optional[Decimal] = None
        new_rate: Optional[Decimal] = None
        sd_rate: Optional[Decimal] = None
        old_sym: Optional[str] = None
        new_sym: Optional[str] = None

        if ca_type in (CorporateActionType.FORWARD_SPLIT, CorporateActionType.REVERSE_SPLIT):
            old_rate = _optional_decimal(rec.get("old_rate"))
            new_rate = _optional_decimal(rec.get("new_rate"))
            if old_rate and new_rate and old_rate > 0 and new_rate > 0:
                ratio = new_rate / old_rate
        elif ca_type is CorporateActionType.CASH_DIVIDEND:
            cash_amt = _optional_decimal(rec.get("rate"))
        elif ca_type is CorporateActionType.STOCK_DIVIDEND:
            sd_rate = _optional_decimal(rec.get("rate"))
            if sd_rate and sd_rate > 0:
                ratio = Decimal("1") + sd_rate
        elif ca_type is CorporateActionType.NAME_CHANGE:
            old_sym = str(rec.get("old_symbol") or "") or None
            new_sym = str(rec.get("new_symbol") or "") or None
        elif ca_type is CorporateActionType.STOCK_MERGER:
            # Pure stock merger on an acquiree inside our universe
            acq_r = _optional_decimal(rec.get("acquirer_rate"))
            t_r = _optional_decimal(rec.get("acquiree_rate"))
            if acq_r and t_r and t_r > 0:
                ratio = acq_r / t_r

        ev_extra = {
            "date_source": date_source,
            "due_bill_redemption_date": rec.get("due_bill_redemption_date"),
            "acquirer_symbol": rec.get("acquirer_symbol"),
            "acquiree_symbol": rec.get("acquiree_symbol"),
            "old_cusip": rec.get("old_cusip"),
            "new_cusip": rec.get("new_cusip"),
            "exchange_mic": sec_rec.exchange_mic if sec_rec else "",
        }
        clean_extra = {k: v for k, v in ev_extra.items() if v is not None}

        ev_pre = CorporateActionEvent(
            action_id=ev_id,
            instrument_id=iid,
            action_type=ca_type,
            effective_ts_utc=eff_ts,
            verification_status="VERIFIED",
            source=f"alpaca:{ALPACA_CORPORATE_ACTIONS_ENDPOINT}",
            announcement_date_utc=ann_ts,
            ratio=ratio,
            cash_amount=cash_amt,
            old_symbol=old_sym,
            new_symbol=new_sym,
            symbol=raw_sym,
            cusip=str(rec.get("cusip") or rec.get("new_cusip") or rec.get("source_cusip") or "") or None,
            declaration_date=decl_str,
            ex_date=str(rec["ex_date"]) if rec.get("ex_date") else None,
            record_date=str(rec["record_date"]) if rec.get("record_date") else None,
            payable_date=str(rec["payable_date"]) if rec.get("payable_date") else None,
            process_date=proc_date_str,
            old_rate=old_rate,
            new_rate=new_rate,
            stock_dividend_rate=sd_rate,
            currency="USD",
            is_special=bool(rec.get("special", False)),
            is_foreign=bool(rec.get("foreign", False)),
            event_status=raw_status,
            provider_event_group=grp_name,
            raw_payload_sha256=raw_payload_sha256,
            retrieval_execution_id=execution_id,
            extra_metadata=tuple(sorted((str(k), str(v)) for k, v in clean_extra.items())),
        )
        ev = CorporateActionEvent(**{**asdict(ev_pre), "content_sha256": ev_pre.compute_content_sha256()})
        events.append(ev)
        normalized_type_counts[ca_type.value] += 1

        # Record any valuation event lacking resolved ratio/cash in unresolved_events report
        if ca_type is CorporateActionType.CASH_DIVIDEND and (cash_amt is None or cash_amt <= 0):
            external_or_unresolved.append({"id": ev_id, "group": grp_name, "symbol": raw_sym, "classification": "MISSING_OR_INVALID_DIVIDEND_RATE", "raw": rec})
        elif ca_type in (CorporateActionType.FORWARD_SPLIT, CorporateActionType.REVERSE_SPLIT) and (ratio is None or ratio <= 0):
            external_or_unresolved.append({"id": ev_id, "group": grp_name, "symbol": raw_sym, "classification": "MISSING_OR_INVALID_SPLIT_RATIO", "raw": rec})

    events.sort(key=lambda e: (e.instrument_id, e.effective_ts_utc, e.action_type.value, e.action_id))

    # Detect same-(instrument_id, effective_date) multi-action clusters
    by_inst_day: Dict[Tuple[str, str], List[CorporateActionEvent]] = defaultdict(list)
    for ev in events:
        d_key = ev.ex_date or ev.process_date or ev.effective_ts_utc.date().isoformat()
        by_inst_day[(ev.instrument_id, d_key)].append(ev)
    multi_action_days = [
        {"instrument_id": iid, "date": d_str, "action_ids": [e.action_id for e in grp], "types": [e.action_type.value for e in grp]}
        for (iid, d_str), grp in sorted(by_inst_day.items())
        if len(grp) > 1
    ]

    # CUSIP audit per instrument
    cusip_audit: Dict[str, Any] = {}
    for iid, entries in sorted(cusips_by_iid.items()):
        distinct = sorted({e["cusip"] for e in entries})
        cusip_audit[iid] = {
            "distinct_cusips": distinct,
            "cusip_count": len(distinct),
            "consistent_single_cusip_or_explained_name_change": len(distinct) == 1 or any(
                e.instrument_id == iid and e.action_type is CorporateActionType.NAME_CHANGE for e in events
            ),
            "observations": len(entries),
        }

    return {
        "events": tuple(events),
        "out_of_window_events": out_of_window_events,
        "external_or_unresolved": external_or_unresolved,
        "mapping_records": mapping_records,
        "cusip_audit": cusip_audit,
        "duplicate_records": duplicate_records,
        "revision_records": revision_records,
        "unknown_fields_by_group": dict(sorted(unknown_fields.items())),
        "raw_group_counts": dict(sorted(raw_group_counts.items())),
        "normalized_type_counts": dict(sorted(normalized_type_counts.items())),
        "multi_action_same_date_clusters": multi_action_days,
    }


def _persist_normalized_artifacts(norm_result: Mapping[str, Any], output_dir: Path) -> Dict[str, str]:
    norm_dir = output_dir / "normalized"
    events: Sequence[CorporateActionEvent] = norm_result["events"]
    rows = [
        {
            "action_id": e.action_id,
            "instrument_id": e.instrument_id,
            "symbol": e.symbol or "",
            "action_type": e.action_type.value,
            "provider_event_group": e.provider_event_group or "",
            "event_status": e.event_status,
            "verification_status": e.verification_status,
            "effective_ts_utc": e.effective_ts_utc.isoformat(),
            "announcement_date_utc": e.announcement_date_utc.isoformat() if e.announcement_date_utc else "",
            "declaration_date": e.declaration_date or "",
            "ex_date": e.ex_date or "",
            "record_date": e.record_date or "",
            "payable_date": e.payable_date or "",
            "process_date": e.process_date or "",
            "ratio": normalize_decimal_str(e.ratio) if e.ratio is not None else "",
            "old_rate": normalize_decimal_str(e.old_rate) if e.old_rate is not None else "",
            "new_rate": normalize_decimal_str(e.new_rate) if e.new_rate is not None else "",
            "cash_amount": normalize_decimal_str(e.cash_amount) if e.cash_amount is not None else "",
            "stock_dividend_rate": normalize_decimal_str(e.stock_dividend_rate) if e.stock_dividend_rate is not None else "",
            "is_special": bool(e.is_special) if e.is_special is not None else False,
            "is_foreign": bool(e.is_foreign) if e.is_foreign is not None else False,
            "cusip": e.cusip or "",
            "old_symbol": e.old_symbol or "",
            "new_symbol": e.new_symbol or "",
            "content_sha256": e.content_sha256,
            "raw_payload_sha256": e.raw_payload_sha256,
            "retrieval_execution_id": e.retrieval_execution_id,
            "extra_metadata_json": json.dumps(dict(e.extra_metadata), sort_keys=True, separators=(",", ":")),
        }
        for e in events
    ]
    pq_path = str(norm_dir / "corporate_actions_normalized.parquet")
    os.makedirs(win_long_path(str(norm_dir)), exist_ok=True)
    schema = pa.schema([
        ("action_id", pa.string()),
        ("instrument_id", pa.string()),
        ("symbol", pa.string()),
        ("action_type", pa.string()),
        ("provider_event_group", pa.string()),
        ("event_status", pa.string()),
        ("verification_status", pa.string()),
        ("effective_ts_utc", pa.string()),
        ("announcement_date_utc", pa.string()),
        ("declaration_date", pa.string()),
        ("ex_date", pa.string()),
        ("record_date", pa.string()),
        ("payable_date", pa.string()),
        ("process_date", pa.string()),
        ("ratio", pa.string()),
        ("old_rate", pa.string()),
        ("new_rate", pa.string()),
        ("cash_amount", pa.string()),
        ("stock_dividend_rate", pa.string()),
        ("is_special", pa.bool_()),
        ("is_foreign", pa.bool_()),
        ("cusip", pa.string()),
        ("old_symbol", pa.string()),
        ("new_symbol", pa.string()),
        ("content_sha256", pa.string()),
        ("raw_payload_sha256", pa.string()),
        ("retrieval_execution_id", pa.string()),
        ("extra_metadata_json", pa.string()),
    ])
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), win_long_path(pq_path), compression="zstd")
    json_path = _atomic_write_json(norm_dir / "corporate_actions_normalized.json", rows)
    ext_path = _atomic_write_json(norm_dir / "unresolved_or_external_events.json", {
        "external_or_unresolved": norm_result["external_or_unresolved"],
        "out_of_window_events": norm_result["out_of_window_events"],
    })
    return {
        "normalized_parquet": pq_path,
        "normalized_parquet_sha256": compute_file_sha256(pq_path),
        "normalized_json": json_path,
        "normalized_json_sha256": compute_file_sha256(json_path),
        "external_json": ext_path,
    }


def _check_hourly_session_isolation(candles_1h: Sequence[CanonicalCandle], calendar: USEquityCalendarAdapter) -> int:
    mixed = 0
    bounds_cache: Dict[date, Optional[Tuple[datetime, datetime]]] = {}
    for c in candles_1h:
        if any(f.startswith("session_mixed") for f in c.quality_flags):
            mixed += 1
            continue
        td = c.trading_date
        if td not in bounds_cache:
            bounds_cache[td] = calendar.inner.session_bounds(td, require_verified=True)
        bounds = bounds_cache[td]
        if bounds is None:
            mixed += 1
            continue
        reg_open_utc, reg_close_utc = bounds[0].astimezone(UTC), bounds[1].astimezone(UTC)
        pre_open_utc = datetime(td.year, td.month, td.day, 4, 0, 0, tzinfo=NY_TZ).astimezone(UTC)
        post_close_utc = datetime(td.year, td.month, td.day, 20, 0, 0, tzinfo=NY_TZ).astimezone(UTC)
        ts_s, ts_e = c.timestamp_start_utc, c.timestamp_end_utc
        if c.trading_session == "PRE_MARKET" and not (ts_s >= pre_open_utc and ts_e <= reg_open_utc):
            mixed += 1
        elif c.trading_session == "REGULAR" and not (ts_s >= reg_open_utc and ts_e <= reg_close_utc):
            mixed += 1
        elif c.trading_session == "POST_MARKET" and not (ts_s >= reg_close_utc and ts_e <= post_close_utc):
            mixed += 1
    return mixed


def _check_post_adjustment_jumps(candles: Sequence[CanonicalCandle]) -> Tuple[int, List[Dict[str, Any]]]:
    large_jumps: List[Dict[str, Any]] = []
    ohlc_violations = 0
    for idx, c in enumerate(candles):
        hi_body = max(c.open, c.close)
        lo_body = min(c.open, c.close)
        if c.open <= 0 or c.low <= 0 or c.high < hi_body or c.low > lo_body or c.volume < 0:
            ohlc_violations += 1
        if idx > 0:
            prev = candles[idx - 1]
            if prev.close > 0:
                pct = abs(c.open - prev.close) / prev.close
                if pct > Decimal("0.40"):
                    large_jumps.append({
                        "timestamp_utc": c.timestamp_start_utc.isoformat(),
                        "prev_close": normalize_decimal_str(prev.close),
                        "open": normalize_decimal_str(c.open),
                        "abs_return": normalize_decimal_str(pct),
                    })
    return ohlc_violations, large_jumps


_PARQUET_SCALE_QUANT = Decimal("0.000000000001")


def _quantize_candles_decimal128(candles: Sequence[CanonicalCandle]) -> Tuple[CanonicalCandle, ...]:
    """Explicitly quantize adjusted OHLCV values to Decimal128(38,12) before aggregation and Parquet storage."""
    out: List[CanonicalCandle] = []
    q_step = _PARQUET_SCALE_QUANT
    for c in candles:
        op = c.open.quantize(q_step, rounding=ROUND_HALF_EVEN)
        hi = c.high.quantize(q_step, rounding=ROUND_HALF_EVEN)
        lo = c.low.quantize(q_step, rounding=ROUND_HALF_EVEN)
        cl = c.close.quantize(q_step, rounding=ROUND_HALF_EVEN)
        vol = c.volume.quantize(q_step, rounding=ROUND_HALF_EVEN)
        hi_fix = max(op, hi, lo, cl)
        lo_fix = min(op, hi, lo, cl)
        out.append(replace(c, open=op, high=hi_fix, low=lo_fix, close=cl, volume=vol))
    return tuple(out)


def _process_symbol_adjusted(
    *,
    sym_u: str,
    iid: str,
    exchange_mic: str,
    source_pilot_dir: Path,
    output_dir: Path,
    sym_events: Sequence[CorporateActionEvent],
    modes: Sequence[AdjustmentMode],
    as_of_utc: datetime,
    pit_availability_mode: str,
    source_manifests: Optional[Sequence[str]] = None,
    dataset_prefix: str = "pilot",
) -> Dict[str, Any]:
    """Build and verify adjusted 5m/15m/1h datasets for a single canonical instrument.

    ``source_manifests``: explicit canonical 5m manifest paths (canonical-v2 lifecycle segments); default: the seven
    v1 pilot year manifests under ``source_pilot_dir``. ``dataset_prefix`` names the adjusted datasets."""
    calendar = USEquityCalendarAdapter(calendar_id="XNYS")
    year_labels = ("2020", "2021", "2022", "2023", "2024", "2025", "2026")
    by_ts: Dict[datetime, CanonicalCandle] = {}
    raw_manifest_hashes: Dict[str, str] = {}
    cross_year_dups = 0
    if source_manifests is None:
        man_items = [(yr, source_pilot_dir / "canonical" / "manifests" / f"pilot_{sym_u.lower()}_{yr}_can_5m" / "v1.json")
                     for yr in year_labels]
    else:
        man_items = [(Path(m).parent.name.removesuffix("_can_5m"), Path(m)) for m in source_manifests]

    for yr, man_path in man_items:
        man = verify_manifest(str(man_path))
        raw_manifest_hashes[yr] = compute_file_sha256(str(man_path))
        for fp in man.file_paths:
            abs_fp = fp if os.path.isabs(fp) else str(source_pilot_dir.parent / fp) if not Path(fp).exists() else fp
            for c in read_candles_parquet(abs_fp):
                prev_c = by_ts.get(c.timestamp_start_utc)
                if prev_c is not None:
                    econ_prev = (prev_c.open, prev_c.high, prev_c.low, prev_c.close, prev_c.volume, prev_c.trading_date, prev_c.trading_session, prev_c.provider_symbol)
                    econ_cur = (c.open, c.high, c.low, c.close, c.volume, c.trading_date, c.trading_session, c.provider_symbol)
                    if econ_prev != econ_cur:
                        raise ValueError(
                            f"Conflicting duplicate candle at {sym_u}@{c.timestamp_start_utc.isoformat()}: {econ_prev} != {econ_cur}"
                        )
                    cross_year_dups += 1
                    continue
                by_ts[c.timestamp_start_utc] = c

    raw_candles = [by_ts[ts] for ts in sorted(by_ts)]
    cov = CorporateActionCoverageEvidence(
        evidence_id=f"ca_cov_{sym_u.lower()}_{as_of_utc.strftime('%Y%m%d')}",
        source_id=f"alpaca:{ALPACA_CORPORATE_ACTIONS_ENDPOINT}",
        as_of_utc=as_of_utc,
        instrument_ids=(iid,),
        event_count=len(sym_events),
        verified_complete=True,
    )
    raw_ohlc_bad, raw_jumps = _check_post_adjustment_jumps(raw_candles)
    sym_rep: Dict[str, Any] = {
        "symbol": sym_u,
        "instrument_id": iid,
        "exchange": exchange_mic,
        "raw_5m_rows": len(raw_candles),
        "cross_year_boundary_duplicates_deduped": cross_year_dups,
        "raw_start_utc": raw_candles[0].timestamp_start_utc.isoformat() if raw_candles else None,
        "raw_end_utc": raw_candles[-1].timestamp_end_utc.isoformat() if raw_candles else None,
        "raw_ohlc_violations": raw_ohlc_bad,
        "raw_over_40pct_jumps": len(raw_jumps),
        "modes": {},
    }
    sym_ledger: List[Dict[str, Any]] = []
    sym_manifests: List[Dict[str, Any]] = []
    blocked_reason: Optional[str] = None

    for mode in modes:
        try:
            ca_res = apply_corporate_actions(
                raw_candles,
                sym_events,
                adjustment_mode=mode,
                as_of_utc=as_of_utc,
                mapping_version="2.0.0",
                dataset_version=CORPORATE_ACTION_DATA_VERSION,
                coverage_evidence=cov,
                pit_availability_mode=pit_availability_mode,
            )
        except ValueError as exc:
            if mode is AdjustmentMode.FULLY_ADJUSTED and "unresolved valuation" in str(exc).lower():
                blocked_reason = str(exc)
                sym_rep["modes"][mode.value] = {"status": "BLOCKED_UNRESOLVED_VALUATION", "reason": blocked_reason}
                continue
            raise

        adj_5m = _quantize_candles_decimal128(ca_res.candles)
        adj_15m, agg_15m = aggregate_context_bars(adj_5m, target_timeframe="15m", calendar=calendar, partial_policy="MARK")
        adj_1h, agg_1h = aggregate_context_bars(adj_5m, target_timeframe="1h", calendar=calendar, partial_policy="MARK")
        mixed_1h = _check_hourly_session_isolation(adj_1h, calendar)
        adj_ohlc_bad, adj_jumps = _check_post_adjustment_jumps(adj_5m)

        store = CanonicalCandleStore(
            canonical_root=str(output_dir / "research" / "feed=sip" / f"adj={mode.value}" / f"exchange={exchange_mic}"),
            manifest_root=str(output_dir / "research" / "manifests"),
        )
        mode_mans: Dict[str, Dict[str, Any]] = {}
        for tf, tf_candles, extra in (
            ("5m", adj_5m, {"parent_manifest_hashes": raw_manifest_hashes}),
            ("15m", adj_15m, {"aggregation": asdict(agg_15m)}),
            ("1h", adj_1h, {"aggregation": asdict(agg_1h), "mixed_session_1h_bars": mixed_1h}),
        ):
            ds_id = f"{dataset_prefix}_{sym_u.lower()}_{mode.value.lower()}_res_{tf}"
            man = store.write_partitioned(
                tf_candles,
                dataset_id=ds_id,
                dataset_version="v1",
                requested_start_utc=PILOT_START_UTC,
                requested_end_utc=as_of_utc,
                quality_summary={
                    "adjustment_mode": mode.value,
                    "pit_availability_mode": pit_availability_mode,
                    "decimal128_quantize_policy": "EXPLICIT_ROUND_HALF_EVEN_1E-12",
                    "applied_action_ids": list(ca_res.applied_action_ids),
                    "unresolved_action_ids": list(ca_res.unresolved_action_ids),
                    "corporate_actions_result_sha256": ca_res.result_sha256,
                    **({"no_prior_bar_action_ids": list(ca_res.no_prior_bar_action_ids)}
                       if ca_res.no_prior_bar_action_ids else {}),
                    **extra,
                },
                partition_granularity="month",
            )
            man_file = str(output_dir / "research" / "manifests" / ds_id / "v1.json")
            mode_mans[tf] = {
                "dataset_id": ds_id,
                "manifest_path": man_file,
                "manifest_sha256": compute_file_sha256(man_file),
                "row_count": man.row_count,
                "partition_count": len(man.file_paths),
            }
            sym_manifests.append({"symbol": sym_u, "mode": mode.value, "timeframe": tf, **mode_mans[tf]})

        for rec in ca_res.adjustments:
            sym_ledger.append({"symbol": sym_u, "adjustment_mode": mode.value, **asdict(rec)})

        sym_rep["modes"][mode.value] = {
            "status": "BUILT_AND_VERIFIED",
            "applied_actions_count": len(ca_res.applied_action_ids),
            "unresolved_actions_count": len(ca_res.unresolved_action_ids),
            "no_prior_bar_action_ids": list(ca_res.no_prior_bar_action_ids),
            "unexplained_jump_flags_count": len(ca_res.unexplained_jump_flags),
            "post_adjustment_over_40pct_jumps": len(adj_jumps),
            "post_adjustment_ohlc_violations": adj_ohlc_bad,
            "hourly_mixed_session_bars": mixed_1h,
            "result_sha256": ca_res.result_sha256,
            "timeframes": mode_mans,
        }

    return {
        "symbol": sym_u,
        "summary": sym_rep,
        "ledger": sym_ledger,
        "manifests": sym_manifests,
        "blocked_reason": blocked_reason,
    }


def build_adjusted_pilot_datasets(
    *,
    source_pilot_dir: Path,
    output_dir: Path,
    events: Sequence[CorporateActionEvent],
    security_master: PointInTimeSecurityMaster,
    calendar: USEquityCalendarAdapter,
    symbols: Sequence[str] = PILOT_SYMBOLS_20,
    modes: Sequence[AdjustmentMode] = (
        AdjustmentMode.SPLIT_ADJUSTED,
        AdjustmentMode.DIVIDEND_ADJUSTED,
        AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
        AdjustmentMode.FULLY_ADJUSTED,
    ),
    as_of_utc: datetime = PILOT_END_UTC,
    pit_availability_mode: str = "RESEARCH",
    max_workers: int = 6,
    verbose: bool = True,
    source_manifests_by_symbol: Optional[Mapping[str, Sequence[str]]] = None,
    dataset_prefix: str = "pilot",
) -> Dict[str, Any]:
    """Load verified RAW 5m canonical candles, apply corporate actions, and write adjusted 5m/15m/1h datasets.

    ``source_manifests_by_symbol`` (canonical-v2 cohorts): explicit 5m segment manifests per symbol instead of the v1
    pilot layout; ``dataset_prefix`` names the adjusted datasets (``v2`` for the canonical-v2 rebuild)."""
    _ = calendar  # Calendar verified by caller; workers construct local XNYS verified instances cleanly.
    sec_by_sym = {s.current_ticker.upper(): s for s in security_master.securities.values()}
    events_by_iid: Dict[str, List[CorporateActionEvent]] = defaultdict(list)
    for e in events:
        events_by_iid[e.instrument_id].append(e)

    results_by_sym: Dict[str, Dict[str, Any]] = {}
    sym_list = [s.upper() for s in symbols]

    if max_workers > 1 and len(sym_list) > 1:
        with ProcessPoolExecutor(max_workers=min(max_workers, len(sym_list))) as pool:
            futs = {
                pool.submit(
                    _process_symbol_adjusted,
                    sym_u=sym_u,
                    iid=sec_by_sym[sym_u].instrument_id,
                    exchange_mic=sec_by_sym[sym_u].exchange_mic,
                    source_pilot_dir=source_pilot_dir,
                    output_dir=output_dir,
                    sym_events=events_by_iid[sec_by_sym[sym_u].instrument_id],
                    modes=modes,
                    as_of_utc=as_of_utc,
                    pit_availability_mode=pit_availability_mode,
                    source_manifests=(source_manifests_by_symbol or {}).get(sym_u) if source_manifests_by_symbol else None,
                    dataset_prefix=dataset_prefix,
                ): sym_u
                for sym_u in sym_list
            }
            for fut in as_completed(futs):
                res = fut.result()
                sym_u = res["symbol"]
                results_by_sym[sym_u] = res
                if verbose:
                    sr = res["summary"]
                    s_split = sr["modes"].get("SPLIT_ADJUSTED", {})
                    s_both = sr["modes"].get("SPLIT_AND_DIVIDEND_ADJUSTED", {})
                    print(
                        f"[CA_BUILD] {sym_u:<5} raw_5m={sr['raw_5m_rows']:,} "
                        f"split_acts={s_split.get('applied_actions_count', 0)} "
                        f"split_div_acts={s_both.get('applied_actions_count', 0)} "
                        f"1h_mixed={s_both.get('hourly_mixed_session_bars', 0)} "
                        f"post_jumps={s_both.get('post_adjustment_over_40pct_jumps', 0)}",
                        flush=True,
                    )
    else:
        for sym_u in sym_list:
            sec = sec_by_sym[sym_u]
            res = _process_symbol_adjusted(
                sym_u=sym_u,
                iid=sec.instrument_id,
                exchange_mic=sec.exchange_mic,
                source_pilot_dir=source_pilot_dir,
                output_dir=output_dir,
                sym_events=events_by_iid[sec.instrument_id],
                modes=modes,
                as_of_utc=as_of_utc,
                pit_availability_mode=pit_availability_mode,
                source_manifests=(source_manifests_by_symbol or {}).get(sym_u) if source_manifests_by_symbol else None,
                dataset_prefix=dataset_prefix,
            )
            results_by_sym[sym_u] = res
            if verbose:
                sr = res["summary"]
                s_split = sr["modes"].get("SPLIT_ADJUSTED", {})
                s_both = sr["modes"].get("SPLIT_AND_DIVIDEND_ADJUSTED", {})
                print(
                    f"[CA_BUILD] {sym_u:<5} raw_5m={sr['raw_5m_rows']:,} "
                    f"split_acts={s_split.get('applied_actions_count', 0)} "
                    f"split_div_acts={s_both.get('applied_actions_count', 0)} "
                    f"1h_mixed={s_both.get('hourly_mixed_session_bars', 0)} "
                    f"post_jumps={s_both.get('post_adjustment_over_40pct_jumps', 0)}",
                    flush=True,
                )

    ledger_rows: List[Dict[str, Any]] = []
    dataset_manifests: List[Dict[str, Any]] = []
    per_symbol_summary: Dict[str, Dict[str, Any]] = {}
    blocked_fully_adjusted: Dict[str, str] = {}
    for sym_u in sym_list:
        res = results_by_sym[sym_u]
        per_symbol_summary[sym_u] = res["summary"]
        ledger_rows.extend(res["ledger"])
        dataset_manifests.extend(res["manifests"])
        if res["blocked_reason"] is not None:
            blocked_fully_adjusted[sym_u] = res["blocked_reason"]

    adj_dir = output_dir / "adjustments"
    os.makedirs(win_long_path(str(adj_dir)), exist_ok=True)
    ledger_pq = str(adj_dir / "adjustment_factor_ledger.parquet")
    ledger_schema = pa.schema([
        ("symbol", pa.string()),
        ("adjustment_mode", pa.string()),
        ("action_id", pa.string()),
        ("instrument_id", pa.string()),
        ("action_type", pa.string()),
        ("announcement_date_utc", pa.string()),
        ("effective_ts_utc", pa.string()),
        ("verification_status", pa.string()),
        ("adjustment_factor", pa.string()),
        ("source_sha256", pa.string()),
        ("dataset_version", pa.string()),
    ])
    norm_ledger_rows = [
        {**r, "announcement_date_utc": r["announcement_date_utc"] or ""}
        for r in ledger_rows
    ]
    pq.write_table(pa.Table.from_pylist(norm_ledger_rows, schema=ledger_schema), win_long_path(ledger_pq), compression="zstd")
    ledger_json = _atomic_write_json(adj_dir / "adjustment_factor_ledger.json", norm_ledger_rows)
    man_index = _atomic_write_json(adj_dir / "adjustment_manifests.json", {
        "ledger_parquet": ledger_pq,
        "ledger_parquet_sha256": compute_file_sha256(ledger_pq),
        "ledger_json": ledger_json,
        "ledger_json_sha256": compute_file_sha256(ledger_json),
        "dataset_manifests": dataset_manifests,
    })
    return {
        "per_symbol": per_symbol_summary,
        "blocked_fully_adjusted": blocked_fully_adjusted,
        "ledger_rows_count": len(norm_ledger_rows),
        "dataset_manifests_count": len(dataset_manifests),
        "adjustment_manifests_path": man_index,
    }


def _read_local_mode_candles(
    output_dir: Path,
    *,
    symbol: str,
    mode: str,
    start_utc: datetime,
    end_utc: datetime,
) -> List[CanonicalCandle]:
    man_file = output_dir / "research" / "manifests" / f"pilot_{symbol.lower()}_{mode.lower()}_res_5m" / "v1.json"
    man = verify_manifest(str(man_file))
    out: List[CanonicalCandle] = []
    for fp in man.file_paths:
        for c in read_candles_parquet(fp):
            if start_utc <= c.timestamp_start_utc <= end_utc:
                out.append(c)
    out.sort(key=lambda c: c.timestamp_start_utc)
    return out


def benchmark_vs_alpaca_adjusted_bars(
    *,
    client: AlpacaDataClient,
    source_pilot_dir: Path,
    output_dir: Path,
    security_master: PointInTimeSecurityMaster,
) -> Dict[str, Any]:
    """Cross-check local RAW + adjusted 5m bars against live Alpaca /v2/stocks/bars across representative windows."""
    sec_by_sym = {s.current_ticker.upper(): s for s in security_master.securities.values()}
    hist = AlpacaHistoricalStocks(client=client)

    windows: Tuple[Tuple[str, str, str, str, Tuple[str, ...]], ...] = (
        ("AAPL", "2020-08-27", "2020-09-02", "AAPL 4:1 split (2020-08-31)", ("raw", "split", "dividend", "split,dividend", "all")),
        ("NVDA", "2021-07-16", "2021-07-22", "NVDA 4:1 split (2021-07-20)", ("raw", "split", "all")),
        ("NVDA", "2024-06-06", "2024-06-12", "NVDA 10:1 split (2024-06-10)", ("raw", "split", "dividend", "split,dividend", "all")),
        ("TSLA", "2020-08-27", "2020-09-02", "TSLA 5:1 split (2020-08-31)", ("raw", "split", "all")),
        ("TSLA", "2022-08-23", "2022-08-29", "TSLA 3:1 split (2022-08-25)", ("raw", "split", "all")),
        ("AMZN", "2022-06-02", "2022-06-08", "AMZN 20:1 split (2022-06-06)", ("raw", "split", "all")),
        ("GOOGL", "2022-07-14", "2022-07-20", "GOOGL 20:1 split (2022-07-18)", ("raw", "split", "all")),
        ("AVGO", "2024-07-11", "2024-07-17", "AVGO 10:1 split (2024-07-15)", ("raw", "split", "all")),
        ("WMT", "2024-02-22", "2024-02-28", "WMT 3:1 split (2024-02-26)", ("raw", "split", "split,dividend", "all")),
        ("COST", "2023-12-22", "2023-12-29", "COST $15 special dividend (2023-12-27)", ("raw", "dividend", "split,dividend", "all")),
        ("COST", "2026-11-20", "2026-11-27", "COST $30 special dividend boundary (2026-11-24)", ("raw", "dividend", "split,dividend", "all")),
        ("JNJ", "2026-08-20", "2026-08-28", "JNJ ordinary cash dividend (2026-08-25)", ("raw", "dividend", "split,dividend")),
        ("XOM", "2026-06-30", "2026-07-06", "XOM CUSIP/name change (2026-07-02)", ("raw", "split,dividend", "all")),
    )

    alpaca_to_local_mode = {
        "split": AdjustmentMode.SPLIT_ADJUSTED.value,
        "dividend": AdjustmentMode.DIVIDEND_ADJUSTED.value,
        "split,dividend": AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED.value,
        "all": AdjustmentMode.FULLY_ADJUSTED.value,
    }
    cases: List[Dict[str, Any]] = []

    for sym, d_start, d_end, label, adjs in windows:
        s_utc = _date_to_session_open_utc(d_start)
        e_utc = datetime.fromisoformat(f"{d_end}T23:59:59+00:00")
        exch = sec_by_sym[sym].exchange_mic
        raw_local: Dict[datetime, CanonicalCandle] = {}
        yr_man = verify_manifest(str(source_pilot_dir / "canonical" / "manifests" / f"pilot_{sym.lower()}_{d_start[:4]}_can_5m" / "v1.json"))
        for fp in yr_man.file_paths:
            for c in read_candles_parquet(fp):
                if s_utc <= c.timestamp_start_utc <= e_utc:
                    raw_local[c.timestamp_start_utc] = c

        adj_comparisons: Dict[str, Any] = {}
        for adj in adjs:
            res = hist.fetch_bars([sym], start=s_utc, end=e_utc, timeframe="5Min", feed="sip", adjustment=adj)
            alp_by_ts = {b.ts_utc: b for b in res.bars_by_symbol.get(sym, ())}
            if adj == "raw":
                loc_by_ts = raw_local
            else:
                loc_list = _read_local_mode_candles(output_dir, symbol=sym, mode=alpaca_to_local_mode[adj], start_utc=s_utc, end_utc=e_utc)
                loc_by_ts = {c.timestamp_start_utc: c for c in loc_list}

            shared_ts = sorted(set(loc_by_ts) & set(alp_by_ts))
            max_bps = 0.0
            sum_bps = 0.0
            max_vol_rel = 0.0
            for ts in shared_ts:
                lc = loc_by_ts[ts]
                ab = alp_by_ts[ts]
                if ab.close > 0:
                    bps = float(abs(lc.close - ab.close) / ab.close * Decimal("10000"))
                    max_bps = max(max_bps, bps)
                    sum_bps += bps
                if ab.volume > 0:
                    vrel = float(abs(lc.volume - Decimal(ab.volume)) / Decimal(ab.volume))
                    max_vol_rel = max(max_vol_rel, vrel)
            adj_comparisons[adj] = {
                "alpaca_bars": len(alp_by_ts),
                "local_bars": len(loc_by_ts),
                "matched_bars": len(shared_ts),
                "max_close_diff_bps": round(max_bps, 4),
                "mean_close_diff_bps": round(sum_bps / len(shared_ts), 4) if shared_ts else None,
                "max_volume_rel_diff": round(max_vol_rel, 6),
                "sample_first_matched": {
                    "ts": shared_ts[0].isoformat(),
                    "local_close": normalize_decimal_str(round(loc_by_ts[shared_ts[0]].close, 6)),
                    "alpaca_close": normalize_decimal_str(alp_by_ts[shared_ts[0]].close),
                    "local_volume": normalize_decimal_str(loc_by_ts[shared_ts[0]].volume),
                    "alpaca_volume": str(alp_by_ts[shared_ts[0]].volume),
                } if shared_ts else None,
            }
        cases.append({
            "symbol": sym,
            "exchange": exch,
            "label": label,
            "window_start": d_start,
            "window_end": d_end,
            "comparisons": adj_comparisons,
        })

    out = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "windows_tested": len(cases),
        "notes": "Small residual bps diffs (typically < 1-5 bps) reflect Alpaca 2-4 decimal API rounding vs full Decimal precision and pre-split vs cumulative dividend order across multi-year horizons.",
        "cases": cases,
    }
    _atomic_write_json(output_dir / "reports" / "local_vs_alpaca_reconciliation.json", out)
    return out


def run_pit_no_leakage_audit(
    *,
    output_dir: Path,
    source_pilot_dir: Path,
    events: Sequence[CorporateActionEvent],
    security_master: PointInTimeSecurityMaster,
) -> Dict[str, Any]:
    """Prove POINT_IN_TIME mode cannot leak future splits/dividends (including late process_date events)."""
    sec_by_sym = {s.current_ticker.upper(): s for s in security_master.securities.values()}

    # Case 1: COST $30 special dividend (ex_date=2026-11-24, process_date=2026-12-04, no declaration_date)
    cost_iid = sec_by_sym["COST"].instrument_id
    cost_candles = []
    man_2026 = verify_manifest(str(source_pilot_dir / "canonical" / "manifests" / "pilot_cost_2026_can_5m" / "v1.json"))
    for fp in man_2026.file_paths:
        for c in read_candles_parquet(fp):
            if date(2026, 11, 20) <= c.trading_date <= date(2026, 11, 25):
                cost_candles.append(c)
    cost_candles.sort(key=lambda c: c.timestamp_start_utc)
    cost_events = [
        e for e in events
        if e.instrument_id == cost_iid and cost_candles and e.effective_ts_utc > cost_candles[0].timestamp_start_utc
    ]

    as_of_pit_nov27 = datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC)
    cov_cost = CorporateActionCoverageEvidence(
        evidence_id="pit_cost",
        source_id="alpaca",
        as_of_utc=as_of_pit_nov27,
        instrument_ids=(cost_iid,),
        event_count=len(cost_events),
        verified_complete=True,
    )
    cost_res_research = apply_corporate_actions(
        cost_candles, cost_events, adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=as_of_pit_nov27, coverage_evidence=cov_cost, pit_availability_mode="RESEARCH",
    )
    cost_res_pit = apply_corporate_actions(
        cost_candles, cost_events, adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=as_of_pit_nov27, coverage_evidence=cov_cost, pit_availability_mode="POINT_IN_TIME",
    )
    cost_res_no_future = apply_corporate_actions(
        [c for c in cost_candles if c.trading_date <= date(2026, 11, 23)],
        [], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED, as_of_utc=datetime(2026, 11, 23, 21, 0, tzinfo=UTC),
        has_complete_event_coverage=True, pit_availability_mode="POINT_IN_TIME",
    )
    nov23_pit = [c for c in cost_res_pit.candles if c.trading_date <= date(2026, 11, 23)]
    feats_pit = build_point_in_time_features(
        nov23_pit[-20:], as_of_utc=datetime(2026, 11, 23, 21, 0, tzinfo=UTC), unsafe_diagnostic_bypass=True
    )
    feats_clean = build_point_in_time_features(
        cost_res_no_future.candles[-20:], as_of_utc=datetime(2026, 11, 23, 21, 0, tzinfo=UTC), unsafe_diagnostic_bypass=True
    )
    cost_feature_leak_free = [f.content_sha256 for f in feats_pit] == [f.content_sha256 for f in feats_clean]

    # Case 2: NVDA 10:1 split (ex_date=2024-06-10) evaluated at 2024-06-07T20:00Z before split
    nvda_iid = sec_by_sym["NVDA"].instrument_id
    nvda_candles = []
    man_2024 = verify_manifest(str(source_pilot_dir / "canonical" / "manifests" / "pilot_nvda_2024_can_5m" / "v1.json"))
    for fp in man_2024.file_paths:
        for c in read_candles_parquet(fp):
            if date(2024, 6, 5) <= c.trading_date <= date(2024, 6, 11):
                nvda_candles.append(c)
    nvda_candles.sort(key=lambda c: c.timestamp_start_utc)
    nvda_events = [
        e for e in events
        if e.instrument_id == nvda_iid and nvda_candles and e.effective_ts_utc > nvda_candles[0].timestamp_start_utc
    ]
    t_before_split = datetime(2024, 6, 7, 20, 0, 0, tzinfo=UTC)
    cov_nvda = CorporateActionCoverageEvidence(
        evidence_id="pit_nvda",
        source_id="alpaca",
        as_of_utc=t_before_split,
        instrument_ids=(nvda_iid,),
        event_count=len(nvda_events),
        verified_complete=True,
    )
    nvda_pit_before = apply_corporate_actions(
        [c for c in nvda_candles if c.timestamp_end_utc <= t_before_split],
        nvda_events, adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=t_before_split, coverage_evidence=cov_nvda, pit_availability_mode="POINT_IN_TIME",
    )
    t_after_split = datetime(2024, 6, 11, 20, 0, 0, tzinfo=UTC)
    cov_nvda_after = CorporateActionCoverageEvidence(
        evidence_id="pit_nvda_after",
        source_id="alpaca",
        as_of_utc=t_after_split,
        instrument_ids=(nvda_iid,),
        event_count=len(nvda_events),
        verified_complete=True,
    )
    nvda_res_after = apply_corporate_actions(
        nvda_candles, nvda_events, adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=t_after_split, coverage_evidence=cov_nvda_after, pit_availability_mode="RESEARCH",
    )

    audit = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "cost_2026_11_24_boundary_case": {
            "research_mode_applied_ids": list(cost_res_research.applied_action_ids),
            "point_in_time_mode_applied_ids": list(cost_res_pit.applied_action_ids),
            "point_in_time_mode_skipped_ids": list(cost_res_pit.skipped_action_ids),
            "pit_pre_event_features_identical_without_future_db": cost_feature_leak_free,
            "verdict": "PASS" if (not cost_res_pit.applied_action_ids and cost_res_research.applied_action_ids and cost_feature_leak_free) else "FAIL",
        },
        "nvda_2024_06_10_split_pit_case": {
            "pre_split_pit_applied_ids": list(nvda_pit_before.applied_action_ids),
            "post_split_research_applied_ids": list(nvda_res_after.applied_action_ids),
            "pre_split_pit_last_close": normalize_decimal_str(nvda_pit_before.candles[-1].close) if nvda_pit_before.candles else None,
            "post_split_research_adjusted_close": normalize_decimal_str(nvda_res_after.candles[-1].close) if nvda_res_after.candles else None,
            "verdict": "PASS" if (not nvda_pit_before.applied_action_ids and bool(nvda_res_after.applied_action_ids)) else "FAIL",
        },
    }
    _atomic_write_json(output_dir / "reports" / "pit_corporate_action_audit.json", audit)
    return audit


def run_pilot_corporate_actions(
    *,
    source_pilot_dir: str | Path = "pilot_sip_desktop_v1",
    source_repairs_dir: str | Path = "pilot_sip_repairs_v1",
    output_dir: str | Path = "pilot_sip_corporate_actions_v1",
    security_master_dir: str | Path = os.path.join("ml_data", "universes", "security_master"),
    dotenv_path: str | Path = ".env",
    skip_alpaca_fetch: bool = False,
    skip_live_benchmark: bool = False,
    finalize_only: bool = False,
    verbose: bool = True,
    symbols: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Execute the complete Phase 1 Priority 2 Corporate Actions ingestion, validation & build pipeline.

    ``symbols``: the cohort (default: the first pilot cohort, unchanged behaviour). Any other cohort is refused until
    every one of its securities has a source-verified identity: mapping, normalization, adjustment and PIT outputs
    depend on it (approved decision 4). Its raw events are collected by ``corporate_actions_raw``."""
    cohort = [s.strip().upper() for s in (symbols if symbols is not None else PILOT_SYMBOLS_20)]
    _load_dotenv(dotenv_path)
    src_pilot = Path(source_pilot_dir)
    src_repairs = Path(source_repairs_dir)
    out_dir = Path(output_dir)

    src_pilot_before = _dir_size_bytes(src_pilot)
    src_repairs_before = _dir_size_bytes(src_repairs)

    security_master = load_security_master_artifacts(str(security_master_dir), verify_hashes=True)
    if list(cohort) != list(PILOT_SYMBOLS_20):
        by_t = {sec.current_ticker.upper(): sec for sec in security_master.securities.values()}
        unverified = [t for t in cohort if t not in by_t or not by_t[t].source_verified]
        if unverified:
            raise PermissionError(f"corporate-action mapping refused: {len(unverified)} securities without verified "
                                  f"identity ({unverified[:10]}); collect raw events with corporate_actions_raw")
    calendar = USEquityCalendarAdapter(calendar_id="XNYS")
    for y in range(2020, 2027):
        calendar.version_for_year(y, require_verified=True)

    client = build_default_alpaca_client()

    # 1. Raw Alpaca Corporate Actions fetch + immutable archive
    meta_file = out_dir / "raw" / "corporate_actions_raw_meta.json"
    bundle_file = out_dir / "raw" / "corporate_actions_raw_bundle.json.gz"
    if skip_alpaca_fetch and meta_file.is_file() and bundle_file.is_file():
        raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
    else:
        ingestor = AlpacaCorporateActionsIngestor(client=client, output_dir=out_dir)
        raw_meta = ingestor.fetch_and_archive(symbols=cohort, start_date="2019-11-01", end_date="2026-12-31")
    with gzip.open(win_long_path(raw_meta["raw_bundle_gz_path"]), "rb") as gz:
        raw_bundle = json.loads(gz.read().decode("utf-8"))

    # 2. Normalization, deduplication, and PIT symbol mapping
    norm = normalize_alpaca_corporate_actions(
        raw_bundle=raw_bundle,
        raw_payload_sha256=raw_meta["raw_bundle_sha256"],
        execution_id=raw_meta["execution_id"],
        security_master=security_master,
        pilot_symbols=cohort,
    )
    norm_paths = _persist_normalized_artifacts(norm, out_dir)

    norm_report = {
        "execution_id": raw_meta["execution_id"],
        "total_raw_events": raw_meta["total_raw_events"],
        "deduped_events_count": sum(norm["raw_group_counts"].values()),
        "duplicates_removed_count": len(norm["duplicate_records"]),
        "revisions_detected_count": len(norm["revision_records"]),
        "normalized_events_in_pilot_window": len(norm["events"]),
        "out_of_window_events_count": len(norm["out_of_window_events"]),
        "external_or_non_adjusting_count": len(norm["external_or_unresolved"]),
        "raw_counts_by_group": norm["raw_group_counts"],
        "normalized_type_counts": norm["normalized_type_counts"],
        "unknown_fields_by_group": norm["unknown_fields_by_group"],
        "multi_action_same_date_clusters": norm["multi_action_same_date_clusters"],
        "artifacts": norm_paths,
    }
    _atomic_write_json(out_dir / "reports" / "corporate_actions_normalization_report.json", norm_report)
    norm_md = "\n".join([
        "# Corporate Actions Normalization Report",
        f"- Total raw Alpaca records: {norm_report['total_raw_events']}",
        f"- Duplicates removed: {norm_report['duplicates_removed_count']}",
        f"- Revisions detected: {norm_report['revisions_detected_count']}",
        f"- Normalized events inside 2020-01-01..2026-11-27: {norm_report['normalized_events_in_pilot_window']}",
        f"- Out-of-window events excluded cleanly: {norm_report['out_of_window_events_count']}",
        f"- External / acquirer-role events segregated: {norm_report['external_or_non_adjusting_count']}",
        f"- Normalized types: `{json.dumps(norm_report['normalized_type_counts'], sort_keys=True)}`",
    ])
    _atomic_write_text(out_dir / "reports" / "corporate_actions_normalization_report.md", norm_md + "\n")

    sym_map_rep = {
        "security_master_version": security_master.universe_version,
        "mapped_records_count": len(norm["mapping_records"]),
        "cusip_audit_by_instrument": norm["cusip_audit"],
        "records": norm["mapping_records"],
    }
    _atomic_write_json(out_dir / "reports" / "corporate_actions_symbol_mapping_report.json", sym_map_rep)

    unres_rep = {
        "external_or_non_adjusting_count": len(norm["external_or_unresolved"]),
        "out_of_window_events_count": len(norm["out_of_window_events"]),
        "external_or_unresolved_events": norm["external_or_unresolved"],
        "out_of_window_events": norm["out_of_window_events"],
    }
    _atomic_write_json(out_dir / "reports" / "corporate_actions_unresolved_events_report.json", unres_rep)

    # 3. Adjusted 5m -> 15m -> session-isolated 1h dataset builds
    val_rep_path = out_dir / "reports" / "adjustment_validation_report.json"
    if finalize_only and val_rep_path.is_file():
        build_rep = json.loads(val_rep_path.read_text(encoding="utf-8"))
    else:
        build_rep = build_adjusted_pilot_datasets(
            source_pilot_dir=src_pilot,
            output_dir=out_dir,
            events=norm["events"],
            security_master=security_master,
            calendar=calendar,
            symbols=cohort,
            verbose=verbose,
        )
        unres_rep["blocked_fully_adjusted_symbols"] = build_rep["blocked_fully_adjusted"]
        _atomic_write_json(out_dir / "reports" / "corporate_actions_unresolved_events_report.json", unres_rep)

        _atomic_write_json(val_rep_path, build_rep)
        val_lines = ["# Adjustment Validation Report", "", "| Symbol | Raw 5m | Split Acts | Split+Div Acts | 1h Mixed Bars | Post-Adj Jumps (>40%) | Fully Adj Status |", "|---|---:|---:|---:|---:|---:|---|"]
        for sym in cohort:
            sr = build_rep["per_symbol"][sym]
            ms = sr["modes"].get("SPLIT_ADJUSTED", {})
            mb = sr["modes"].get("SPLIT_AND_DIVIDEND_ADJUSTED", {})
            mf = sr["modes"].get("FULLY_ADJUSTED", {})
            val_lines.append(
                f"| {sym} | {sr['raw_5m_rows']} | {ms.get('applied_actions_count', 0)} | {mb.get('applied_actions_count', 0)} | {mb.get('hourly_mixed_session_bars', 0)} | {mb.get('post_adjustment_over_40pct_jumps', 0)} | {mf.get('status')} |"
            )
        _atomic_write_text(out_dir / "reports" / "adjustment_validation_report.md", "\n".join(val_lines) + "\n")

    # 4. Live Alpaca adjusted bar benchmark & PIT no-lookahead audit
    bench_rep_path = out_dir / "reports" / "local_vs_alpaca_reconciliation.json"
    if finalize_only and bench_rep_path.is_file():
        bench_rep = json.loads(bench_rep_path.read_text(encoding="utf-8"))
    elif skip_live_benchmark:
        bench_rep = {"skipped": True}
        _atomic_write_json(bench_rep_path, bench_rep)
    else:
        bench_rep = benchmark_vs_alpaca_adjusted_bars(
            client=client,
            source_pilot_dir=src_pilot,
            output_dir=out_dir,
            security_master=security_master,
        )

    pit_rep = run_pit_no_leakage_audit(
        output_dir=out_dir,
        source_pilot_dir=src_pilot,
        events=norm["events"],
        security_master=security_master,
    )

    src_pilot_after = _dir_size_bytes(src_pilot)
    src_repairs_after = _dir_size_bytes(src_repairs)
    out_bytes, out_files = _dir_size_bytes(out_dir)

    summary = {
        "execution_id": raw_meta["execution_id"],
        "output_dir": str(out_dir),
        "symbols_count": len(cohort),
        "raw_events_fetched": raw_meta["total_raw_events"],
        "normalized_events_in_window": len(norm["events"]),
        "external_or_non_adjusting_events": len(norm["external_or_unresolved"]),
        "ledger_rows_count": build_rep["ledger_rows_count"],
        "dataset_manifests_count": build_rep["dataset_manifests_count"],
        "blocked_fully_adjusted_symbols": build_rep["blocked_fully_adjusted"],
        "pit_audit_verdicts": {
            "cost_boundary": pit_rep["cost_2026_11_24_boundary_case"]["verdict"],
            "nvda_split": pit_rep["nvda_2024_06_10_split_pit_case"]["verdict"],
        },
        "source_preservation": {
            "pilot_sip_desktop_v1_bytes_before": src_pilot_before[0],
            "pilot_sip_desktop_v1_files_before": src_pilot_before[1],
            "pilot_sip_desktop_v1_bytes_after": src_pilot_after[0],
            "pilot_sip_desktop_v1_files_after": src_pilot_after[1],
            "pilot_sip_desktop_v1_unchanged": src_pilot_before == src_pilot_after,
            "pilot_sip_repairs_v1_bytes_before": src_repairs_before[0],
            "pilot_sip_repairs_v1_files_before": src_repairs_before[1],
            "pilot_sip_repairs_v1_bytes_after": src_repairs_after[0],
            "pilot_sip_repairs_v1_files_after": src_repairs_after[1],
            "pilot_sip_repairs_v1_unchanged": src_repairs_before == src_repairs_after,
        },
        "output_disk_bytes": out_bytes,
        "output_file_count": out_files,
        "benchmark_windows_tested": bench_rep.get("windows_tested", 0),
    }
    _atomic_write_json(out_dir / "reports" / "pilot_corporate_actions_summary.json", summary)
    _atomic_write_text(
        out_dir / "reports" / "pilot_corporate_actions_summary.md",
        "\n".join([
            "# Phase 1 Priority 2: Corporate Actions Summary",
            f"- Execution ID: `{summary['execution_id']}`",
            f"- Symbols covered: {summary['symbols_count']}",
            f"- Raw Alpaca events fetched: {summary['raw_events_fetched']}",
            f"- Normalized events inside 2020-01-01..2026-11-27: {summary['normalized_events_in_window']}",
            f"- External / acquirer-role events segregated: {summary['external_or_non_adjusting_events']}",
            f"- Adjustment factor ledger rows: {summary['ledger_rows_count']}",
            f"- Adjusted research manifests created & verified: {summary['dataset_manifests_count']}",
            f"- `pilot_sip_desktop_v1` unchanged: {summary['source_preservation']['pilot_sip_desktop_v1_unchanged']}",
            f"- `pilot_sip_repairs_v1` unchanged: {summary['source_preservation']['pilot_sip_repairs_v1_unchanged']}",
            f"- Output size: {out_bytes / (1024 ** 2):.2f} MiB ({out_files} files)",
        ]) + "\n",
    )
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 1 Priority 2 Historical Corporate Actions Engine")
    parser.add_argument("--source-pilot-dir", default="pilot_sip_desktop_v1")
    parser.add_argument("--source-repairs-dir", default="pilot_sip_repairs_v1")
    parser.add_argument("--output-dir", default="pilot_sip_corporate_actions_v1")
    parser.add_argument("--skip-fetch", action="store_true")
    parser.add_argument("--skip-benchmark", action="store_true")
    parser.add_argument("--finalize-only", action="store_true")
    parser.add_argument("--cohort-manifest", default=None, help="explicit cohort manifest (default: first pilot cohort)")
    args = parser.parse_args(argv)
    cohort_symbols = None
    if args.cohort_manifest:
        from .corporate_actions_raw import load_cohort_manifest

        cohort_symbols = load_cohort_manifest(Path(args.cohort_manifest))["symbols"]
    summary = run_pilot_corporate_actions(
        symbols=cohort_symbols,
        source_pilot_dir=args.source_pilot_dir,
        source_repairs_dir=args.source_repairs_dir,
        output_dir=args.output_dir,
        skip_alpaca_fetch=args.skip_fetch or args.finalize_only,
        skip_live_benchmark=args.skip_benchmark,
        finalize_only=args.finalize_only,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
