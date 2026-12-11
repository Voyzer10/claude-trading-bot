"""Alpaca (Basic, free plan) adapter for the provider-independent contracts.

Wraps the existing, unchanged ``ml_data.us.historical.AlpacaHistoricalStocks`` / ``AlpacaDataClient``:

* never constructs a client and never reads credentials: the caller injects a configured instance;
* refuses an injected bars client that would persist raw pages (``checkpoint_dir``) unless the descriptor's storage
  rights are PERMITTED (owner decision O-2 is still open, so the default is NOT_CONFIRMED);
* declares only what the existing code implements: BARS (1m/5m/15m/1h; feeds sip/iex; raw/split/dividend/all) and
  SECURITY_METADATA (``/v2/assets``, in memory). Trades/quotes for stocks are not implemented by the existing client
  and are therefore NOT declared (fail closed);
* coverage and limits come from Alpaca's public plan documentation (read 2026-12-08), so entitlement is
  ``ASSUMED_FROM_PUBLIC_DOCS`` until an account-level probe (step A1) confirms it;
* maps Alpaca exceptions to the provider error taxonomy and enforces half-open ``[start, end)`` bars (the existing
  parser keeps a bar stamped exactly at ``end``; the adapter drops it and counts it as out of range).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .contracts import (
    CANONICAL_TIMEFRAMES,
    BarsRequest,
    BarsResult,
    CapabilityDeclaration,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    LatencyMode,
    LicenceError,
    LicenceTerms,
    MalformedResponseError,
    PaginationIncompleteError,
    PermanentProviderError,
    ProviderBar,
    ProviderDescriptor,
    ProviderPolicyError,
    RateLimitedError,
    RateLimitPolicy,
    RequestValidationError,
    SecurityRecord,
    StorageRights,
    Support,
    TransientProviderError,
)
from .policy import authorize_bars_request, require_persistent_storage, require_free_provider
from .symbols import normalize_symbol, to_provider_symbol

UTC = timezone.utc
ALPACA_PROVIDER_ID = "alpaca"
ALPACA_ADAPTER_VERSION = "alpaca-adapter-1.1.0"
ALPACA_DOCS = "https://docs.alpaca.markets/docs/about-market-data-api"
_TF_TO_ALPACA = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "1h": "1Hour"}
_ADJ_TO_ALPACA = {"raw": "raw", "split": "split", "dividend": "dividend", "all": "all"}


IMPLEMENTED_TIMEFRAMES = ("1m", "5m", "15m", "1h")
IMPLEMENTED_FEEDS = ("sip", "iex")
IMPLEMENTED_ADJUSTMENTS = ("raw", "split", "dividend", "all")


def alpaca_basic_descriptor(*, storage_confirmation_ref: Optional[str] = None,
                            o2_authorization_path: Optional[Union[str, Path]] = None,
                            evidence_base_dir: Optional[Union[str, Path]] = None,
                            now_utc: Optional[datetime] = None,
                            storage_root: Optional[Union[str, Path]] = None,
                            feeds: Sequence[str] = IMPLEMENTED_FEEDS,
                            timeframes: Sequence[str] = IMPLEMENTED_TIMEFRAMES,
                            entitlement_confirmation_ref: Optional[str] = None,
                            asof_support: Support = Support.SUPPORTED) -> ProviderDescriptor:
    """Descriptor for Alpaca's free Basic plan.

    * feeds/timeframes are configurable subsets of what the wrapped client implements;
    * storage is ``NOT_CONFIRMED`` by default and ``APPROVED`` **only** after full cryptographic and scope
      verification of an archived O-2 authorization bundle via ``o2_authorization_path``; passing a bare
      ``storage_confirmation_ref`` without a verified archived bundle raises ``LicenceError`` (R6-10);
    * entitlement is CONFIRMED only with a ref to an authorised account probe (A1), otherwise ASSUMED_FROM_PUBLIC_DOCS;
    * point-in-time and delisted coverage stay UNKNOWN until measured.
    """
    bad_f = [f for f in feeds if f not in IMPLEMENTED_FEEDS]
    bad_t = [t for t in timeframes if t not in IMPLEMENTED_TIMEFRAMES]
    if bad_f or bad_t or not feeds or not timeframes:
        raise ProviderPolicyError(f"unsupported Alpaca feeds {bad_f} / timeframes {bad_t} (or empty selection)")
    if storage_confirmation_ref is not None and o2_authorization_path is None:
        raise LicenceError(
            "bare storage_confirmation_ref cannot grant Alpaca storage without a verified archived o2_authorization_path"
        )
    if o2_authorization_path is not None:
        from .o2_authorization import verify_o2_authorization

        o2_res = verify_o2_authorization(
            o2_authorization_path,
            now_utc=now_utc if now_utc is not None else datetime.now(UTC),
            expected_authorization_id=storage_confirmation_ref,
            expected_provider=ALPACA_PROVIDER_ID,
            base_dir=evidence_base_dir,
            requested_feeds=feeds,
            requested_intervals=timeframes,
            requested_storage_root=storage_root,
        )
        storage = o2_res.storage_rights
        ref: Optional[str] = o2_res.authorization_id
        rec_path: Optional[str] = o2_res.record_path
        rec_sha: Optional[str] = o2_res.canonical_json_sha256
        ev_base = str(evidence_base_dir) if evidence_base_dir is not None else None
        terms_source = f"O-2 verified authorization {o2_res.authorization_id}"
        terms_verified_on: Optional[str] = o2_res.effective_utc.date().isoformat()
        licence_notes = f"Verified O-2 authorization ({o2_res.retention_policy}); expires {o2_res.expires_utc.isoformat()}."
    else:
        storage = StorageRights.NOT_CONFIRMED
        ref = None
        rec_path = None
        rec_sha = None
        ev_base = None
        terms_source = "Owner's Alpaca account agreement (not verified / OD-AGREEMENT open)"
        terms_verified_on = None
        licence_notes = "Owner decision O-2 (local storage & retention authorization) pending verified archived record."
    ent = EntitlementStatus.CONFIRMED if entitlement_confirmation_ref else EntitlementStatus.ASSUMED_FROM_PUBLIC_DOCS
    return ProviderDescriptor(
        provider_id=ALPACA_PROVIDER_ID,
        adapter_version=ALPACA_ADAPTER_VERSION,
        plan="BASIC_FREE",
        is_paid=False,
        network_required=True,
        capabilities=(
            CapabilityDeclaration(
                kind=DataKind.BARS, coverage_start=date(2016, 1, 1), coverage_end_lag=timedelta(minutes=15),
                entitlement=ent, source=ALPACA_DOCS, timeframes=tuple(timeframes), feeds=tuple(feeds),
                adjustments=IMPLEMENTED_ADJUSTMENTS, exchanges=("US_CONSOLIDATED",),
                latency_mode=LatencyMode.HISTORICAL_ONLY,
                pagination="next_page_token; max 10000 points/page; repeated token or page cap -> incomplete (fail closed)",
                point_in_time=Support.UNKNOWN, delisted_coverage=Support.UNKNOWN, asof_support=asof_support,
                known_limitations=(
                    "Basic plan history 'Since 2016' (public docs, not account-verified)",
                    "latest 15 minutes restricted on Basic",
                    "iex feed is a single venue: volume not comparable with SIP",
                    "delisted-symbol coverage unmeasured",
                    "entitlement assumed from public docs until an authorised account probe (A1)",
                ),
                notes="Rate limit 200 calls/min on Basic (public docs, 2026-12-08)."),
            CapabilityDeclaration(
                kind=DataKind.SECURITY_METADATA, coverage_start=date(2016, 1, 1), coverage_end_lag=timedelta(0),
                entitlement=ent, source="https://docs.alpaca.markets/reference/get-v2-assets",
                latency_mode=LatencyMode.REALTIME, pagination="single response (no pagination)",
                point_in_time=Support.NOT_SUPPORTED, delisted_coverage=Support.UNKNOWN,
                known_limitations=("current snapshot only; not a point-in-time listing history",),
                notes="active + inactive asset lists, held in memory"),
        ),
        licence=LicenceTerms(
            storage_rights=storage, redistribution_allowed=False, terms_source=terms_source,
            terms_verified_on=terms_verified_on, owner_confirmation_ref=ref, notes=licence_notes,
            authorization_record_path=rec_path, authorization_manifest_sha256=rec_sha, evidence_base_dir=ev_base),
        rate_limit=RateLimitPolicy(requests_per_minute=200, max_retries=2, base_backoff_s=1.0, max_backoff_s=30.0),
    )


def _map_alpaca_error(exc: Exception) -> Exception:
    from ..us.exceptions import (
        AlpacaAuthError,
        AlpacaBlockedEndpointError,
        AlpacaInputError,
        AlpacaPaginationIncompleteError,
        AlpacaRateLimitError,
        AlpacaSubscriptionError,
    )

    msg = str(exc)[:300]
    if isinstance(exc, AlpacaRateLimitError):
        return RateLimitedError(msg)
    if isinstance(exc, (AlpacaSubscriptionError, AlpacaAuthError)):
        return EntitlementError(msg)
    if isinstance(exc, AlpacaPaginationIncompleteError):
        return PaginationIncompleteError(msg)
    if isinstance(exc, AlpacaBlockedEndpointError):
        return ProviderPolicyError(msg)
    if isinstance(exc, AlpacaInputError):
        return RequestValidationError(msg)
    low = msg.lower()
    if "malformed" in low or "invalid ohlc" in low or "negative volume" in low:
        return MalformedResponseError(msg)
    if "timeout" in low or "connection" in low:
        return TransientProviderError(msg)
    return PermanentProviderError(msg)


def _require_shared_alpaca_limiter(client: Any) -> Any:
    """The wrapped client must draw from a shared run budget (section 6): no per-client unbounded replacement."""
    from .alpaca_rate_limit import SharedAlpacaRateLimiter

    lim = getattr(client, "rate_limiter", None)
    if not isinstance(lim, SharedAlpacaRateLimiter):
        raise ProviderPolicyError("Alpaca client must use a SharedAlpacaRateLimiter bound to the run's RateLimiterRegistry")
    return lim.shared


class AlpacaBarsAdapter:
    """HistoricalBarsProvider over an injected AlpacaHistoricalStocks instance."""

    def __init__(self, historical: Any, *, descriptor: Optional[ProviderDescriptor] = None,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
                 require_asof: Optional[bool] = None, max_pages_per_request: Optional[int] = None) -> None:
        """``require_asof`` (Phase 2.4, R1-02): None means True whenever the wrapped client would reach the network
        (no injected transport), so a real historical request without an explicit ``asof`` date is refused. Offline
        clients with an injected transport keep the opt-in behaviour unless ``require_asof=True`` is passed.
        ``max_pages_per_request`` is the plan's page cap (fail closed at the cap; default: client default 500)."""
        from ..us.historical import AlpacaHistoricalStocks

        if not isinstance(historical, AlpacaHistoricalStocks):
            raise ProviderPolicyError("an injected AlpacaHistoricalStocks instance is required (no implicit client/credentials)")
        self._d = descriptor or alpaca_basic_descriptor()
        require_free_provider(self._d)
        if self._d.provider_id.strip().lower() != ALPACA_PROVIDER_ID:
            raise ProviderPolicyError(
                f"AlpacaBarsAdapter requires provider_id={ALPACA_PROVIDER_ID!r} (got {self._d.provider_id!r})"
            )
        self._now = now_fn
        if self._d.licence.storage_rights in (StorageRights.REVOKED, StorageRights.EXPIRED, StorageRights.PROHIBITED):
            raise LicenceError(f"alpaca adapter refused: storage_rights={self._d.licence.storage_rights.value}")
        if getattr(historical, "checkpoint_dir", None):
            require_persistent_storage(
                self._d,
                purpose="alpaca raw-page checkpoints",
                now_utc=self._now(),
                storage_root=getattr(historical, "checkpoint_dir", None),
            )
        self.rate_limiter = _require_shared_alpaca_limiter(historical.client)
        network = getattr(historical.client, "_transport", None) is None
        if require_asof is None:
            require_asof = network
        if not isinstance(require_asof, bool):
            raise ProviderPolicyError("require_asof must be a bool")
        if network and not require_asof:
            raise ProviderPolicyError("a network Alpaca client cannot disable require_asof (R1-02)")
        if network and max_pages_per_request is None:
            raise ProviderPolicyError("a network Alpaca client needs an explicit max_pages_per_request (plan page cap)")
        if max_pages_per_request is not None and (isinstance(max_pages_per_request, bool)
                                                  or not isinstance(max_pages_per_request, int)
                                                  or not (1 <= max_pages_per_request <= 500)):
            raise ProviderPolicyError("max_pages_per_request must be an int in [1, 500]")
        self.require_asof = require_asof
        self.max_pages_per_request = max_pages_per_request
        self._h = historical

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def fetch_bars(self, request: BarsRequest) -> BarsResult:
        from ..us.exceptions import AlpacaAdapterError

        if self.require_asof and request.asof is None:
            raise RequestValidationError("this adapter requires an explicit historical asof date (R1-02: no implicit "
                                         "present-day symbol mapping on a network request)")
        ck_dir = getattr(self._h, "checkpoint_dir", None)
        need_storage = (getattr(self._h.client, "_transport", None) is None) or bool(ck_dir)
        authorize_bars_request(
            self._d,
            request,
            now_utc=self._now(),
            require_storage_rights=need_storage,
            storage_root=ck_dir,
        )
        provider_syms = [to_provider_symbol(s, class_separator=".") for s in request.symbols]
        extra: Dict[str, Any] = {}
        if self.max_pages_per_request is not None:
            extra["max_pages"] = self.max_pages_per_request
        try:
            res = self._h.fetch_bars(provider_syms, timeframe=_TF_TO_ALPACA[request.timeframe], start=request.start_utc,
                                     end=request.end_utc, feed=request.feed, adjustment=_ADJ_TO_ALPACA[request.adjustment],
                                     asof=request.asof, **extra)
        except AlpacaAdapterError as exc:
            raise _map_alpaca_error(exc) from exc
        if not res.pagination_complete:
            raise PaginationIncompleteError(f"alpaca pagination incomplete after {res.pages_fetched} pages")
        step = CANONICAL_TIMEFRAMES[request.timeframe]
        out: Dict[str, Tuple[ProviderBar, ...]] = {}
        oor = res.out_of_range_dropped
        expected_asof = request.asof.isoformat() if request.asof is not None else None
        for sym in request.symbols:
            rows: List[ProviderBar] = []
            for b in res.bars_by_symbol.get(to_provider_symbol(sym, class_separator="."), []):
                if not (request.start_utc <= b.ts_utc < request.end_utc):
                    oor += 1
                    continue
                if expected_asof is not None and b.asof is not None and b.asof != expected_asof:
                    raise MalformedResponseError(f"bar asof mismatch for {sym}: expected {expected_asof}, got {b.asof!r}")
                rows.append(ProviderBar(
                    symbol=sym, timeframe=request.timeframe, start_utc=b.ts_utc, end_utc=b.ts_utc + step,
                    open=b.open, high=b.high, low=b.low, close=b.close, volume=Decimal(int(b.volume)),
                    provider_id=ALPACA_PROVIDER_ID, feed=b.feed, adjustment=request.adjustment,
                    source_record_id=f"alpaca:{b.feed}:{b.adjustment}:{sym}:{b.ts_utc.isoformat()}",
                    trade_count=b.trade_count, vwap=b.vwap, asof=request.asof))
            out[sym] = tuple(rows)
        unexpected = sorted(set(res.bars_by_symbol) - {to_provider_symbol(s, class_separator=".") for s in request.symbols})
        notes_list: List[str] = []
        if request.asof is not None:
            notes_list.append(f"asof={request.asof.isoformat()}")
        if unexpected:
            notes_list.append(f"unexpected symbols in response ignored: {unexpected}")
        return BarsResult(provider_id=ALPACA_PROVIDER_ID, request=request, bars_by_symbol=out,
                          pages_fetched=res.pages_fetched, pagination_complete=True,
                          duplicates_dropped=res.duplicates_dropped, out_of_range_dropped=oor, notes=tuple(notes_list),
                          descriptor_sha256=self._d.sha256, adapter_version=self._d.adapter_version,
                          asof=request.asof)


class AlpacaSecurityMetadataAdapter:
    """SecurityMetadataProvider over an injected AlpacaDataClient (in-memory; no raw snapshot persisted)."""

    def __init__(self, client: Any, *, descriptor: Optional[ProviderDescriptor] = None,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        from ..us.client import AlpacaDataClient

        if not isinstance(client, AlpacaDataClient):
            raise ProviderPolicyError("an injected AlpacaDataClient instance is required (no implicit client/credentials)")
        self._d = descriptor or alpaca_basic_descriptor()
        require_free_provider(self._d)
        if self._d.provider_id.strip().lower() != ALPACA_PROVIDER_ID:
            raise ProviderPolicyError(
                f"AlpacaSecurityMetadataAdapter requires provider_id={ALPACA_PROVIDER_ID!r} (got {self._d.provider_id!r})"
            )
        self.rate_limiter = _require_shared_alpaca_limiter(client)
        self._c, self._now = client, now_fn

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def list_securities(self) -> Tuple[SecurityRecord, ...]:
        from ..universes.security_master import normalize_exchange_mic
        from ..us.exceptions import AlpacaAdapterError

        self._d.capability(DataKind.SECURITY_METADATA)
        as_of = self._now()
        out: List[SecurityRecord] = []
        for status in ("active", "inactive"):
            try:
                resp = self._c.request("trading", "/v2/assets", params={"status": status, "asset_class": "us_equity"})
            except AlpacaAdapterError as exc:
                raise _map_alpaca_error(exc) from exc
            if not isinstance(resp.body, list):
                raise MalformedResponseError("/v2/assets body must be a list")
            for a in resp.body:
                try:
                    sym = normalize_symbol(str(a["symbol"]))
                except (KeyError, RequestValidationError):
                    continue  # unsupported symbol shapes are skipped, never guessed
                out.append(SecurityRecord(symbol=sym, name=str(a.get("name") or ""),
                                          exchange_mic=normalize_exchange_mic(str(a.get("exchange") or "UNKNOWN")),
                                          security_class=str(a.get("class") or ""), status=status.upper(),
                                          provider_id=ALPACA_PROVIDER_ID, provider_asset_id=str(a.get("id") or ""), as_of_utc=as_of))
        return tuple(sorted(out, key=lambda r: (r.symbol, r.status)))
