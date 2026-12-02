"""Workstream 5, 6 & 13: Consolidated SIP Historical Ingestion, Historical Ticker Resolution, and Scalable Streaming."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.checkpoints import IngestionCheckpointStore
from ..universes.security_master import (
    InstrumentLifecycle,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SymbolMappingRecord,
)
from ..universes.us_universe import USCandidateUniverse
from ..us.client import AlpacaDataClient
from ..us.config import UTC_TZ, inspect_alpaca_credentials
from ..us.exceptions import (
    AlpacaAdapterError,
    AlpacaAuthError,
    AlpacaInputError,
    AlpacaPaginationIncompleteError,
    AlpacaRateLimitError,
    AlpacaSubscriptionError,
)
from ..us.historical import expected_us_session_timestamps
from .quality import verify_calendar_coverage

DEFAULT_COVERAGE_JSON_PATH = os.path.join("ml_data", "datasets", "reports", "us_5m_coverage.json")
DEFAULT_COVERAGE_MD_PATH = os.path.join("ml_data", "datasets", "reports", "us_5m_coverage.md")
ALPACA_MARKET_DATA_API_VERSION = "v2"
ALPACA_BARS_ENDPOINT = "/v2/stocks/bars"


class RetrievalStatus(str, Enum):
    RETRIEVED = "RETRIEVED"
    PARTIALLY_RETRIEVED = "PARTIALLY_RETRIEVED"
    NO_DATA_AVAILABLE = "NO_DATA_AVAILABLE"
    INACTIVE_DURING_PERIOD = "INACTIVE_DURING_PERIOD"
    DELISTED_BEFORE_PERIOD = "DELISTED_BEFORE_PERIOD"
    HISTORICAL_SYMBOL_UNRESOLVED = "HISTORICAL_SYMBOL_UNRESOLVED"
    ACCESS_UNAVAILABLE = "ACCESS_UNAVAILABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    FEED_MISMATCH = "FEED_MISMATCH"


@dataclass(frozen=True)
class SIPEntitlementCheck:
    entitled: bool
    status: str  # VERIFIED | BLOCKED_BY_PROVIDER_ACCESS
    feed: str
    api_version: str
    checked_at_utc: str
    details: str


@dataclass(frozen=True)
class SymbolRetrievalResult:
    symbol: str
    instrument_id: str
    feed_requested: str
    feed_returned: Optional[str]
    status: str  # RetrievalStatus value
    pages_fetched: int
    pagination_complete: bool
    raw_bar_count: int
    earliest_ts_utc: Optional[str]
    latest_ts_utc: Optional[str]
    raw_bars: Tuple[Dict[str, Any], ...]
    raw_payload_sha256: str
    raw_pages: Tuple[Dict[str, Any], ...] = ()
    api_version: str = ALPACA_MARKET_DATA_API_VERSION
    endpoint: str = ALPACA_BARS_ENDPOINT
    retrieval_timestamp_utc: str = ""
    retrieval_started_at_utc: str = ""
    retrieval_completed_at_utc: str = ""
    request_ids: Tuple[str, ...] = ()
    page_tokens: Tuple[str, ...] = ()
    historical_tickers_used: Tuple[str, ...] = ()
    expected_bar_count: int = 0
    retrieved_bar_count: int = 0
    coverage_ratio: float = 0.0
    response_status: int = 200
    error_message: Optional[str] = None
    chunk_ids: Tuple[str, ...] = ()


def verify_sip_entitlement(
    client: Optional[AlpacaDataClient],
    *,
    probe_symbol: str = "AAPL",
    probe_start_utc: Optional[datetime] = None,
    probe_end_utc: Optional[datetime] = None,
) -> SIPEntitlementCheck:
    """Verify explicit SIP entitlement before bulk ingestion; stops ingestion on failure (no IEX fallback)."""
    now_utc = datetime.now(timezone.utc)
    if client is None:
        return SIPEntitlementCheck(
            entitled=False,
            status="BLOCKED_BY_PROVIDER_ACCESS",
            feed="sip",
            api_version=ALPACA_MARKET_DATA_API_VERSION,
            checked_at_utc=now_utc.isoformat(),
            details="AlpacaDataClient not configured / credentials absent",
        )
    end = probe_end_utc or (now_utc.replace(second=0, microsecond=0))
    start = probe_start_utc or (end.replace(hour=max(0, end.hour - 1)))
    try:
        resp = client.request(
            "data",
            "/v2/stocks/bars",
            params={
                "symbols": probe_symbol,
                "timeframe": "5Min",
                "start": start.astimezone(UTC_TZ).isoformat().replace("+00:00", "Z"),
                "end": end.astimezone(UTC_TZ).isoformat().replace("+00:00", "Z"),
                "feed": "sip",
                "adjustment": "raw",
                "limit": 1,
            },
        )
        body = resp.body or {}
        returned_feed = str(body.get("feed") or "sip").lower()
        if returned_feed != "sip":
            return SIPEntitlementCheck(
                entitled=False,
                status="BLOCKED_BY_PROVIDER_ACCESS",
                feed="sip",
                api_version=ALPACA_MARKET_DATA_API_VERSION,
                checked_at_utc=now_utc.isoformat(),
                details=f"Provider returned non-SIP feed {returned_feed!r}; IEX fallback forbidden",
            )
        return SIPEntitlementCheck(
            entitled=True,
            status="VERIFIED",
            feed="sip",
            api_version=ALPACA_MARKET_DATA_API_VERSION,
            checked_at_utc=now_utc.isoformat(),
            details="SIP entitlement verified",
        )
    except (AlpacaAuthError, AlpacaSubscriptionError, Exception) as exc:
        return SIPEntitlementCheck(
            entitled=False,
            status="BLOCKED_BY_PROVIDER_ACCESS",
            feed="sip",
            api_version=ALPACA_MARKET_DATA_API_VERSION,
            checked_at_utc=now_utc.isoformat(),
            details=str(exc)[:200],
        )


class AlpacaHistoricalIngestor:
    """Idempotent, checkpointed, SIP-only historical 5m retriever with historical ticker resolution & bounded concurrency."""

    def __init__(
        self,
        *,
        client: Optional[AlpacaDataClient] = None,
        checkpoint_store: Optional[IngestionCheckpointStore] = None,
        download_tracker: Optional[Any] = None,
        execution_id: str = "exec-1",
        feed: str = "sip",
        adjustment: str = "raw",
        requests_per_second: float = 20.0,
        max_retries: int = 3,
        backoff_base_s: float = 0.05,
    ) -> None:
        if feed != "sip":
            raise AlpacaInputError(
                f"Authoritative market data feed must be 'sip' (got {feed!r}); silent fallback to IEX is forbidden"
            )
        self.client = client
        self.checkpoint_store = checkpoint_store
        self.download_tracker = download_tracker
        self.execution_id = execution_id
        self.feed = feed
        self.adjustment = adjustment
        self.requests_per_second = max(0.1, float(requests_per_second))
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self._rate_lock = threading.Lock()
        self._last_req_ts = 0.0

    def _throttle(self) -> None:
        min_interval = 1.0 / self.requests_per_second
        with self._rate_lock:
            now = time.monotonic()
            wait = min_interval - (now - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()

    def _sleep_or_stop(self, seconds: float, stop_event: Optional[threading.Event]) -> None:
        if seconds <= 0:
            return
        if stop_event is not None:
            if stop_event.wait(seconds):
                raise InterruptedError("Ingestion interrupted by user stop signal")
        else:
            time.sleep(seconds)

    def _request_with_retry_info(self, params: Dict[str, Any], *, stop_event: Optional[threading.Event] = None):
        assert self.client is not None
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Ingestion interrupted by user stop signal")
            self._throttle()
            try:
                return self.client.request("data", ALPACA_BARS_ENDPOINT, params=params), attempt
            except (AlpacaAuthError, AlpacaSubscriptionError, AlpacaInputError):
                raise
            except AlpacaRateLimitError as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                self._sleep_or_stop(self.backoff_base_s * (2 ** attempt), stop_event)
            except AlpacaAdapterError as exc:
                sc = getattr(exc, "status_code", None)
                msg_s = str(exc)
                transient = sc in (429, 500, 502, 503, 504) or any(
                    tok in msg_s for tok in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "timeout", "temporarily")
                )
                if transient and attempt < self.max_retries:
                    last_exc = exc
                    self._sleep_or_stop(self.backoff_base_s * (2 ** attempt), stop_event)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _request_with_retry(self, params: Dict[str, Any], *, stop_event: Optional[threading.Event] = None):
        resp, _ = self._request_with_retry_info(params, stop_event=stop_event)
        return resp

    def _fetch_ticker_window(
        self,
        *,
        instrument_id: str,
        ticker: str,
        start_utc: datetime,
        end_utc: datetime,
        limit: int,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> SymbolRetrievalResult:
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.client is None:
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=None,
                status=RetrievalStatus.ACCESS_UNAVAILABLE.value,
                pages_fetched=0,
                pagination_complete=False,
                raw_bar_count=0,
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=(),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                historical_tickers_used=(ticker,),
                error_message="AlpacaDataClient not configured / credentials absent",
            )

        ckpt_key = {
            "instrument_id": instrument_id,
            "symbol": ticker,
            "timeframe": "5Min",
            "start": start_utc.astimezone(UTC_TZ).isoformat(),
            "end": end_utc.astimezone(UTC_TZ).isoformat(),
            "feed": self.feed,
            "adjustment": self.adjustment,
        }
        chunk_id = f"{instrument_id}|{ticker}|5Min|{start_utc.astimezone(UTC_TZ).isoformat()}|{end_utc.astimezone(UTC_TZ).isoformat()}"
        if self.checkpoint_store is not None:
            cached = self.checkpoint_store.load(ckpt_key)
            tracker_ok = True
            if self.download_tracker is not None:
                try:
                    cur_ck = self.download_tracker.get_resume_cursor(chunk_id)
                    tracker_ok = bool(cur_ck["pagination_exhausted"])
                except Exception:
                    tracker_ok = False
            if cached is not None and cached.get("state", {}).get("pagination_complete") is True and tracker_ok:
                st = cached["state"]
                bars = tuple(st.get("raw_bars", []))
                return SymbolRetrievalResult(
                    symbol=ticker,
                    instrument_id=instrument_id,
                    feed_requested=self.feed,
                    feed_returned=st.get("feed_returned"),
                    status=st["status"],
                    pages_fetched=int(st["pages_fetched"]),
                    pagination_complete=True,
                    raw_bar_count=len(bars),
                    earliest_ts_utc=st.get("earliest_ts_utc"),
                    latest_ts_utc=st.get("latest_ts_utc"),
                    raw_bars=bars,
                    raw_payload_sha256=st["raw_payload_sha256"],
                    retrieval_timestamp_utc=st.get("retrieval_timestamp_utc", now_iso),
                    request_ids=tuple(st.get("request_ids", ())),
                    page_tokens=tuple(st.get("page_tokens", ())),
                    historical_tickers_used=(ticker,),
                )

        all_bars: List[Dict[str, Any]] = []
        raw_pages: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        pages = 0
        req_ids: List[str] = []
        page_tokens: List[str] = []
        seen_tokens: set[str] = set()
        feed_returned: Optional[str] = None
        last_status_code = 200
        started_iso = now_iso
        chunk_id = f"{instrument_id}|{ticker}|5Min|{start_utc.astimezone(UTC_TZ).isoformat()}|{end_utc.astimezone(UTC_TZ).isoformat()}"

        if self.download_tracker is not None:
            import gzip as _gzip

            self.download_tracker.register_chunk(
                chunk_id=chunk_id,
                execution_id=self.execution_id,
                instrument_id=instrument_id,
                historical_symbol=ticker,
                timeframe="5Min",
                requested_start_utc=start_utc.astimezone(UTC_TZ).isoformat(),
                requested_end_utc=end_utc.astimezone(UTC_TZ).isoformat(),
                feed=self.feed,
                adjustment_mode=self.adjustment,
            )
            cursor = self.download_tracker.get_resume_cursor(chunk_id)
            if cursor["verified_page_count"] > 0 and not cursor["pagination_exhausted"]:
                for vp in cursor["verified_pages"]:
                    body_vp = json.loads(_gzip.decompress(open(vp["raw_archive_path"], "rb").read()).decode("utf-8"))
                    sym_vp = ((body_vp.get("bars") or {}).get(ticker)) or []
                    for b in sym_vp:
                        row = dict(b)
                        row.setdefault("S", ticker)
                        all_bars.append(row)
                    raw_pages.append({"page_index": vp["page_index"], "next_page_token": vp["next_page_token"], "response_body": body_vp})
                    pages = vp["page_index"]
                    if vp["next_page_token"]:
                        page_tokens.append(vp["next_page_token"])
                        seen_tokens.add(vp["next_page_token"])
                page_token = cursor["next_page_token"]

        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("Ingestion interrupted by user stop signal")
                params: Dict[str, Any] = {
                    "symbols": ticker,
                    "timeframe": "5Min",
                    "start": start_utc.astimezone(UTC_TZ).isoformat().replace("+00:00", "Z"),
                    "end": end_utc.astimezone(UTC_TZ).isoformat().replace("+00:00", "Z"),
                    "feed": self.feed,
                    "adjustment": self.adjustment,
                    "limit": limit,
                }
                if page_token is not None:
                    params["page_token"] = page_token
                    if page_token not in page_tokens:
                        page_tokens.append(page_token)
                req_ts_iso = datetime.now(timezone.utc).isoformat()
                resp, retries_used = self._request_with_retry_info(params, stop_event=stop_event)
                resp_ts_iso = datetime.now(timezone.utc).isoformat()
                last_status_code = int(getattr(resp, "status_code", 200))
                pages += 1
                rid = (resp.headers or {}).get("X-Request-ID") or (resp.headers or {}).get("x-request-id")
                if rid:
                    req_ids.append(str(rid))
                body = resp.body
                if not isinstance(body, Mapping):
                    raise ValueError("INVALID_RESPONSE: response body must be a JSON object")
                resp_feed = body.get("feed")
                if resp_feed is not None and str(resp_feed).lower() != self.feed:
                    raise AlpacaInputError(
                        f"FEED_MISMATCH: requested {self.feed!r}, got {resp_feed!r} (IEX fallback forbidden)"
                    )
                feed_returned = str(resp_feed).lower() if resp_feed is not None else self.feed

                next_tok = body.get("next_page_token")
                if next_tok is not None and str(next_tok) != "":
                    next_tok_s = str(next_tok)
                    if next_tok_s == page_token or next_tok_s in seen_tokens:
                        raise AlpacaPaginationIncompleteError(
                            f"PAGINATION_LOOP: repeated next_page_token {next_tok_s!r} at page {pages} for {ticker}"
                        )
                    seen_tokens.add(next_tok_s)

                raw_pages.append(
                    {
                        "page_index": pages,
                        "request_id": str(rid) if rid else None,
                        "status_code": last_status_code,
                        "page_token": page_token,
                        "next_page_token": next_tok,
                        "request_params": dict(params),
                        "ticker_window": {
                            "ticker": ticker,
                            "start_utc": start_utc.astimezone(UTC_TZ).isoformat(),
                            "end_utc": end_utc.astimezone(UTC_TZ).isoformat(),
                        },
                        "response_body": dict(body),
                    }
                )

                bars_map = body.get("bars")
                if bars_map is not None and not isinstance(bars_map, Mapping):
                    raise ValueError("INVALID_RESPONSE: 'bars' field must be a mapping")
                sym_bars = (bars_map or {}).get(ticker) or []
                if not isinstance(sym_bars, list):
                    raise ValueError(f"INVALID_RESPONSE: bars[{ticker!r}] must be a list")
                for b in sym_bars:
                    if not isinstance(b, Mapping):
                        raise ValueError("INVALID_RESPONSE: bar record must be a mapping")
                    row = dict(b)
                    row.setdefault("S", ticker)
                    all_bars.append(row)

                if self.download_tracker is not None:
                    self.download_tracker.record_page(
                        chunk_id=chunk_id,
                        execution_id=self.execution_id,
                        instrument_id=instrument_id,
                        historical_symbol=ticker,
                        timeframe="5Min",
                        requested_start_utc=start_utc.astimezone(UTC_TZ).isoformat(),
                        requested_end_utc=end_utc.astimezone(UTC_TZ).isoformat(),
                        feed=self.feed,
                        adjustment_mode=self.adjustment,
                        endpoint=ALPACA_BARS_ENDPOINT,
                        query_params=params,
                        request_timestamp_utc=req_ts_iso,
                        response_status=last_status_code,
                        response_timestamp_utc=resp_ts_iso,
                        page_index=pages,
                        page_token_sent=page_token,
                        next_page_token=next_tok,
                        response_body=body,
                        returned_record_count=len(sym_bars),
                        retry_count=retries_used,
                        headers=resp.headers or {},
                    )

                if progress_callback is not None:
                    progress_callback(
                        {
                            "event": "page",
                            "symbol": ticker,
                            "start_utc": start_utc.astimezone(UTC_TZ).isoformat(),
                            "end_utc": end_utc.astimezone(UTC_TZ).isoformat(),
                            "page": pages,
                            "page_rows": len(sym_bars),
                            "window_cumulative_rows": len(all_bars),
                            "status_code": last_status_code,
                            "retries": retries_used,            # ingestor-level retries this page needed
                            "next_page": bool(next_tok),        # pagination: another page follows
                        }
                    )

                page_token = next_tok
                if not page_token:
                    break

            completed_iso = datetime.now(timezone.utc).isoformat()
            ts_vals = [str(b["t"]) for b in all_bars if b.get("t")]
            earliest = min(ts_vals) if ts_vals else None
            latest = max(ts_vals) if ts_vals else None
            raw_sha = hashlib.sha256(
                json.dumps(all_bars, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            status = RetrievalStatus.RETRIEVED.value if all_bars else RetrievalStatus.NO_DATA_AVAILABLE.value

            if self.checkpoint_store is not None:
                self.checkpoint_store.save(
                    ckpt_key,
                    {
                        "status": status,
                        "feed_returned": feed_returned,
                        "pages_fetched": pages,
                        "pagination_complete": True,
                        "earliest_ts_utc": earliest,
                        "latest_ts_utc": latest,
                        "raw_bars": all_bars,
                        "raw_payload_sha256": raw_sha,
                        "retrieval_timestamp_utc": completed_iso,
                        "retrieval_started_at_utc": started_iso,
                        "retrieval_completed_at_utc": completed_iso,
                        "request_ids": req_ids,
                        "page_tokens": page_tokens,
                        "response_status": last_status_code,
                    },
                )
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=status,
                pages_fetched=pages,
                pagination_complete=True,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=earliest,
                latest_ts_utc=latest,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=raw_sha,
                raw_pages=tuple(raw_pages),
                retrieval_timestamp_utc=completed_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=completed_iso,
                request_ids=tuple(req_ids),
                page_tokens=tuple(page_tokens),
                historical_tickers_used=(ticker,),
                response_status=last_status_code,
            )
        except (AlpacaAuthError, AlpacaSubscriptionError) as exc:
            if progress_callback is not None:
                progress_callback(
                    {
                        "event": "error",
                        "symbol": ticker,
                        "start_utc": start_utc.astimezone(UTC_TZ).isoformat(),
                        "end_utc": end_utc.astimezone(UTC_TZ).isoformat(),
                        "page": pages,
                        "page_rows": 0,
                        "window_cumulative_rows": len(all_bars),
                        "error": str(exc)[:200],
                    }
                )
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=RetrievalStatus.ACCESS_UNAVAILABLE.value,
                pages_fetched=pages,
                pagination_complete=False,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=datetime.now(timezone.utc).isoformat(),
                request_ids=tuple(req_ids),
                historical_tickers_used=(ticker,),
                response_status=getattr(exc, "status_code", 403) or 403,
                error_message=str(exc)[:200],
            )
        except AlpacaPaginationIncompleteError as exc:
            if self.download_tracker is not None:
                from .download_tracker import ChunkState

                try:
                    self.download_tracker.transition_chunk(chunk_id, ChunkState.FAILED, reason=str(exc)[:200])
                except Exception:
                    pass
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=RetrievalStatus.INVALID_RESPONSE.value,
                pages_fetched=pages,
                pagination_complete=False,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=datetime.now(timezone.utc).isoformat(),
                request_ids=tuple(req_ids),
                historical_tickers_used=(ticker,),
                response_status=last_status_code,
                error_message=str(exc)[:200],
            )
        except AlpacaInputError as exc:
            if progress_callback is not None:
                progress_callback(
                    {
                        "event": "error",
                        "symbol": ticker,
                        "start_utc": start_utc.astimezone(UTC_TZ).isoformat(),
                        "end_utc": end_utc.astimezone(UTC_TZ).isoformat(),
                        "page": pages,
                        "page_rows": 0,
                        "window_cumulative_rows": len(all_bars),
                        "error": str(exc)[:200],
                    }
                )
            st = RetrievalStatus.FEED_MISMATCH.value if "FEED_MISMATCH" in str(exc) else RetrievalStatus.INVALID_RESPONSE.value
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=st,
                pages_fetched=pages,
                pagination_complete=False,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=datetime.now(timezone.utc).isoformat(),
                request_ids=tuple(req_ids),
                historical_tickers_used=(ticker,),
                response_status=last_status_code,
                error_message=str(exc)[:200],
            )
        except ValueError as exc:
            st = RetrievalStatus.INVALID_RESPONSE.value if "INVALID_RESPONSE" in str(exc) else RetrievalStatus.PARTIALLY_RETRIEVED.value
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=st,
                pages_fetched=pages,
                pagination_complete=False,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=datetime.now(timezone.utc).isoformat(),
                request_ids=tuple(req_ids),
                historical_tickers_used=(ticker,),
                response_status=last_status_code,
                error_message=str(exc)[:200],
            )
        except InterruptedError:
            raise
        except Exception as exc:
            if progress_callback is not None:
                progress_callback(
                    {
                        "event": "error",
                        "symbol": ticker,
                        "start_utc": start_utc.astimezone(UTC_TZ).isoformat(),
                        "end_utc": end_utc.astimezone(UTC_TZ).isoformat(),
                        "page": pages,
                        "page_rows": 0,
                        "window_cumulative_rows": len(all_bars),
                        "error": str(exc)[:200],
                    }
                )
            return SymbolRetrievalResult(
                symbol=ticker,
                instrument_id=instrument_id,
                feed_requested=self.feed,
                feed_returned=feed_returned,
                status=RetrievalStatus.PARTIALLY_RETRIEVED.value if all_bars else RetrievalStatus.ACCESS_UNAVAILABLE.value,
                pages_fetched=pages,
                pagination_complete=False,
                raw_bar_count=len(all_bars),
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=tuple(all_bars),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=now_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=datetime.now(timezone.utc).isoformat(),
                request_ids=tuple(req_ids),
                historical_tickers_used=(ticker,),
                response_status=getattr(exc, "status_code", 500) or 500,
                error_message=str(exc)[:200],
            )

    def fetch_instrument_5m(
        self,
        security: SecurityMasterRecord,
        *,
        symbol_mappings: Sequence[SymbolMappingRecord],
        start_utc: datetime,
        end_utc: datetime,
        limit: int = 10000,
        calendar: Optional[USEquityCalendarAdapter] = None,
        require_verified_calendar: bool = False,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> SymbolRetrievalResult:
        """Retrieve 5m SIP bars using the exact historical ticker active in each [start, end) sub-interval
        and validate coverage against the exchange trading-calendar expected-bar schedule.
        """
        started_iso = datetime.now(timezone.utc).isoformat()
        if security.delisting_effective_utc is not None and security.delisting_effective_utc <= start_utc:
            return SymbolRetrievalResult(
                symbol=security.current_ticker,
                instrument_id=security.instrument_id,
                feed_requested=self.feed,
                feed_returned=None,
                status=RetrievalStatus.DELISTED_BEFORE_PERIOD.value,
                pages_fetched=0,
                pagination_complete=True,
                raw_bar_count=0,
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=(),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=started_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=started_iso,
                error_message="Instrument delisted before requested start_utc",
            )
        if security.listing_effective_utc >= end_utc or security.lifecycle_state is InstrumentLifecycle.INACTIVE_UNVERIFIED:
            return SymbolRetrievalResult(
                symbol=security.current_ticker,
                instrument_id=security.instrument_id,
                feed_requested=self.feed,
                feed_returned=None,
                status=RetrievalStatus.INACTIVE_DURING_PERIOD.value,
                pages_fetched=0,
                pagination_complete=True,
                raw_bar_count=0,
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=(),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=started_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=started_iso,
                error_message="Instrument inactive during requested period",
            )

        eff_start = max(start_utc, security.listing_effective_utc)
        eff_end = min(end_utc, security.delisting_effective_utc) if security.delisting_effective_utc else end_utc

        relevant = [
            m for m in sorted(symbol_mappings, key=lambda x: x.effective_start_utc)
            if m.instrument_id == security.instrument_id
            and (m.effective_end_utc is None or m.effective_end_utc > eff_start)
            and m.effective_start_utc < eff_end
        ]
        if not relevant:
            return SymbolRetrievalResult(
                symbol=security.current_ticker,
                instrument_id=security.instrument_id,
                feed_requested=self.feed,
                feed_returned=None,
                status=RetrievalStatus.HISTORICAL_SYMBOL_UNRESOLVED.value,
                pages_fetched=0,
                pagination_complete=False,
                raw_bar_count=0,
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=(),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=started_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=started_iso,
                error_message="No active SymbolMappingRecord in requested range",
            )

        # Verify contiguous symbol mapping coverage across [eff_start, eff_end)
        cursor = eff_start
        for m in relevant:
            if m.effective_start_utc > cursor:
                return SymbolRetrievalResult(
                    symbol=security.current_ticker,
                    instrument_id=security.instrument_id,
                    feed_requested=self.feed,
                    feed_returned=None,
                    status=RetrievalStatus.HISTORICAL_SYMBOL_UNRESOLVED.value,
                    pages_fetched=0,
                    pagination_complete=False,
                    raw_bar_count=0,
                    earliest_ts_utc=None,
                    latest_ts_utc=None,
                    raw_bars=(),
                    raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                    retrieval_timestamp_utc=started_iso,
                    retrieval_started_at_utc=started_iso,
                    retrieval_completed_at_utc=started_iso,
                    error_message=f"Gap in symbol mapping between {cursor.isoformat()} and {m.effective_start_utc.isoformat()}",
                )
            cursor = max(cursor, m.effective_end_utc or eff_end)
        if cursor < eff_end:
            return SymbolRetrievalResult(
                symbol=security.current_ticker,
                instrument_id=security.instrument_id,
                feed_requested=self.feed,
                feed_returned=None,
                status=RetrievalStatus.HISTORICAL_SYMBOL_UNRESOLVED.value,
                pages_fetched=0,
                pagination_complete=False,
                raw_bar_count=0,
                earliest_ts_utc=None,
                latest_ts_utc=None,
                raw_bars=(),
                raw_payload_sha256=hashlib.sha256(b"[]").hexdigest(),
                retrieval_timestamp_utc=started_iso,
                retrieval_started_at_utc=started_iso,
                retrieval_completed_at_utc=started_iso,
                error_message=f"Symbol mapping ended at {cursor.isoformat()} before {eff_end.isoformat()}",
            )

        combined_bars: List[Dict[str, Any]] = []
        combined_pages: List[Dict[str, Any]] = []
        total_pages = 0
        all_complete = True
        tickers_used: List[str] = []
        chunk_ids: List[str] = []
        req_ids: List[str] = []
        page_tokens: List[str] = []
        last_err: Optional[str] = None
        last_status = RetrievalStatus.RETRIEVED.value
        last_status_code = 200

        for m in relevant:
            sub_start = max(eff_start, m.effective_start_utc)
            sub_end = min(eff_end, m.effective_end_utc) if m.effective_end_utc is not None else eff_end
            if sub_start >= sub_end:
                continue
            tickers_used.append(m.ticker)
            chunk_ids.append(
                f"{security.instrument_id}|{m.ticker}|5Min|{sub_start.astimezone(UTC_TZ).isoformat()}|{sub_end.astimezone(UTC_TZ).isoformat()}"
            )
            sub_res = self._fetch_ticker_window(
                instrument_id=security.instrument_id,
                ticker=m.ticker,
                start_utc=sub_start,
                end_utc=sub_end,
                limit=limit,
                progress_callback=progress_callback,
                stop_event=stop_event,
            )
            total_pages += sub_res.pages_fetched
            req_ids.extend(sub_res.request_ids)
            page_tokens.extend(sub_res.page_tokens)
            combined_bars.extend(sub_res.raw_bars)
            combined_pages.extend(sub_res.raw_pages)
            last_status_code = sub_res.response_status
            if not sub_res.pagination_complete:
                all_complete = False
                last_status = sub_res.status
                last_err = sub_res.error_message

        cal = calendar or USEquityCalendarAdapter(calendar_id=security.exchange_mic)
        if require_verified_calendar:
            verify_calendar_coverage(cal, exchange=security.exchange_mic, start_utc=eff_start, end_utc=eff_end)
        expected_ts = expected_us_session_timestamps(
            cal.inner,
            "5Min",
            eff_start,
            eff_end,
            require_verified=require_verified_calendar and bool(cal.inner.verified_years),
        )
        seen_ts = set()
        for b in combined_bars:
            t_raw = b.get("t")
            if t_raw:
                try:
                    seen_ts.add(datetime.fromisoformat(str(t_raw).replace("Z", "+00:00")).astimezone(UTC_TZ))
                except ValueError:
                    pass
        expected_cnt = len(expected_ts)
        covered_cnt = sum(1 for ts in expected_ts if ts in seen_ts) if expected_cnt > 0 else len(seen_ts)
        cov_ratio = (covered_cnt / expected_cnt) if expected_cnt > 0 else (1.0 if combined_bars else 0.0)

        if not all_complete:
            status = last_status
        elif not combined_bars:
            status = RetrievalStatus.NO_DATA_AVAILABLE.value
        elif expected_cnt > 0 and covered_cnt < expected_cnt:
            status = RetrievalStatus.PARTIALLY_RETRIEVED.value
            last_err = last_err or f"Partial coverage: {covered_cnt}/{expected_cnt} expected 5m bars"
        else:
            status = RetrievalStatus.RETRIEVED.value

        completed_iso = datetime.now(timezone.utc).isoformat()
        ts_vals = [str(b["t"]) for b in combined_bars if b.get("t")]
        raw_sha = hashlib.sha256(
            json.dumps(combined_bars, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return SymbolRetrievalResult(
            symbol=security.current_ticker,
            instrument_id=security.instrument_id,
            feed_requested=self.feed,
            feed_returned=self.feed if combined_bars else None,
            status=status,
            pages_fetched=total_pages,
            pagination_complete=all_complete,
            raw_bar_count=len(combined_bars),
            earliest_ts_utc=min(ts_vals) if ts_vals else None,
            latest_ts_utc=max(ts_vals) if ts_vals else None,
            raw_bars=tuple(combined_bars),
            raw_payload_sha256=raw_sha,
            raw_pages=tuple(combined_pages),
            retrieval_timestamp_utc=completed_iso,
            retrieval_started_at_utc=started_iso,
            retrieval_completed_at_utc=completed_iso,
            request_ids=tuple(req_ids),
            page_tokens=tuple(page_tokens),
            historical_tickers_used=tuple(dict.fromkeys(tickers_used)),
            expected_bar_count=expected_cnt,
            retrieved_bar_count=covered_cnt,
            coverage_ratio=cov_ratio,
            response_status=last_status_code,
            error_message=last_err,
            chunk_ids=tuple(chunk_ids),
        )

    def fetch_universe_5m_streaming(
        self,
        master: PointInTimeSecurityMaster,
        *,
        start_utc: datetime,
        end_utc: datetime,
        batch_size: int = 50,
        max_concurrency: int = 4,
        limit: int = 10000,
    ) -> Iterator[Tuple[SymbolRetrievalResult, ...]]:
        """Bounded-memory, bounded-concurrency streaming batch retrieval across thousands of securities."""
        securities = sorted(master.securities.values(), key=lambda s: s.instrument_id)
        for offset in range(0, len(securities), max(1, batch_size)):
            chunk = securities[offset : offset + max(1, batch_size)]
            results: List[SymbolRetrievalResult] = []
            with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as pool:
                futs = {
                    pool.submit(
                        self.fetch_instrument_5m,
                        sec,
                        symbol_mappings=master.symbol_mappings,
                        start_utc=start_utc,
                        end_utc=end_utc,
                        limit=limit,
                    ): sec.instrument_id
                    for sec in chunk
                }
                for fut in as_completed(futs):
                    results.append(fut.result())
            results.sort(key=lambda r: r.instrument_id)
            yield tuple(results)


def generate_us_5m_coverage_reports(
    *,
    universe_id: str,
    universe_version: str,
    universe_sha256: str,
    rows: Sequence[Dict[str, Any]],
    requested_start_utc: datetime,
    requested_end_utc: datetime,
    sip_entitlement: SIPEntitlementCheck,
    historical_universe_coverage_status: str,
    feed: str = "sip",
    json_path: str = DEFAULT_COVERAGE_JSON_PATH,
    md_path: str = DEFAULT_COVERAGE_MD_PATH,
) -> Tuple[str, str]:
    """Persist machine-readable JSON and Markdown coverage reports separating universe coverage & SIP coverage."""
    creds = inspect_alpaca_credentials()
    doc = {
        "report_version": "2.0.0",
        "universe_id": universe_id,
        "universe_version": universe_version,
        "universe_sha256": universe_sha256,
        "historical_universe_coverage_status": historical_universe_coverage_status,
        "sip_entitlement": asdict(sip_entitlement),
        "symbol_count": len(rows),
        "feed": feed,
        "requested_start_utc": requested_start_utc.astimezone(UTC_TZ).isoformat(),
        "requested_end_utc": requested_end_utc.astimezone(UTC_TZ).isoformat(),
        "credential_status": creds,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "instruments": list(rows),
    }
    os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, sort_keys=True)

    lines = [
        "# US Equity 5-Minute SIP Coverage Report",
        "",
        f"- **Universe**: `{universe_id}` v`{universe_version}` (`{universe_sha256}`)",
        f"- **Historical Universe Coverage**: `{historical_universe_coverage_status}`",
        f"- **SIP Entitlement**: `{sip_entitlement.status}` ({sip_entitlement.details})",
        f"- **Feed**: `{feed}`",
        f"- **Requested Window**: `{doc['requested_start_utc']}` to `{doc['requested_end_utc']}`",
        f"- **Credentials**: `{json.dumps(creds, sort_keys=True)}`",
        f"- **Instruments Reported**: {len(rows)}",
        "",
        "| Symbol | Instrument ID | Status | 5m Bars | Missing | Dup | Out-of-Order | Invalid | Rejected | Manifest chunks | Replay chunks | Earliest | Latest |",
        "|---|---|---|---:|---:|---:|---:|---:|---|---|---|---|---|",
    ]

    def _rej(r: Dict[str, Any]) -> str:
        if "rejected_bars_by_reason" not in r:
            return "n/a"
        rb = r.get("rejected_bars_by_reason")
        if rb is None:
            return "unknown (legacy chunk)"
        return f"{sum(rb.values())}" + (f" ({', '.join(f'{k}={v}' for k, v in sorted(rb.items()))})" if rb else "")

    def _chunks(r: Dict[str, Any], kind: str) -> str:
        if f"{kind}_verified_chunks" not in r:
            return "n/a"
        return f"{r[f'{kind}_verified_chunks']}/{r.get('expected_chunks')} {r.get(f'{kind}_status', '')}".strip()

    for r in rows:
        lines.append(
            f"| {r['symbol']} | `{r['instrument_id']}` | {r['provider_access_status']} | "
            f"{r['bar_count_5m']} | {r['missing_expected_bars']} | {r['duplicate_bars']} | "
            f"{r['out_of_order_records']} | {r['invalid_bars']} | {_rej(r)} | {_chunks(r, 'manifest')} | "
            f"{_chunks(r, 'replay')} | {r.get('earliest_ts_utc') or 'N/A'} | {r.get('latest_ts_utc') or 'N/A'} |"
        )
    lines += [
        "",
        "Rejected = raw bars returned by the provider but not stored, by reason: SESSION_VIOLATION_CLOSED (bar starts "
        "outside 04:00-20:00 ET, or 04:00-17:00 ET on early-close days; a bar starting exactly at the session end is "
        "outside), OUT_OF_REQUESTED_WINDOW (bar belongs to the adjacent chunk), invalid OHLCV / timestamps. Manifest / "
        "Replay chunks = chunks with verified manifests / reproduced replay out of expected; a symbol is COMPLETE only "
        "when all of its chunks are.",
    ]
    os.makedirs(os.path.dirname(os.path.abspath(md_path)), exist_ok=True)
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return json_path, md_path
