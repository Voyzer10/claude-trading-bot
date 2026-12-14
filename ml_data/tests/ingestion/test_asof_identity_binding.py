"""Phase 2.4 (R1-02, R1-03, R2-17): a network ingestion run requires an explicit asof, and the asof date must lie in
the validity interval of the identity the ticker resolves to over the request range. Offline, temp storage only."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from ml_data.ingestion.identity import StaticIdentityResolver, SymbolIdentity
from ml_data.ingestion.run import IngestionRun
from ml_data.providers.contracts import BarsRequest, RequestValidationError
from ml_data.tests.ingestion import _fx

UTC = timezone.utc


class NetworkFlagged:
    """The fake provider, but declaring network_required=True (as the Alpaca adapter does)."""

    def __init__(self, inner):
        self._inner = inner
        self.descriptor = replace(inner.descriptor, network_required=True)
        self.rate_limiter = inner.rate_limiter

    def fetch_bars(self, request):
        return self._inner.fetch_bars(request)


def _run(tmp_path, *, identities=None, network=False):
    reg, clock = _fx.registry()
    prov = _fx.provider(reg)
    if network:
        prov = NetworkFlagged(prov)
    return IngestionRun(str(tmp_path), run_id="asof1", provider=prov, registry=reg,
                        identities=identities or _fx.identities(), calendar_id="XNYS", code_version="t",
                        now_fn=lambda: _fx.NOW, sleeper=clock.sleep)


def _req(asof=None, require=False):
    return BarsRequest(symbols=("AAPL",), timeframe="5m", start_utc=datetime(2024, 3, 7, tzinfo=UTC),
                       end_utc=datetime(2024, 3, 13, tzinfo=UTC), feed="synthetic", asof=asof, require_asof=require)


def test_network_run_without_asof_is_refused_before_any_fetch(tmp_path):
    run = _run(tmp_path, network=True)
    with pytest.raises(RequestValidationError):
        run.execute(_req(), chunk=timedelta(days=2))
    assert not list((tmp_path / "run_manifests").glob("*.json"))


def test_asof_inside_identity_validity_is_bound_and_recorded(tmp_path):
    m = _run(tmp_path).execute(_req(asof=date(2024, 3, 12)), chunk=timedelta(days=2))
    assert m["identity_asof_binding"] == {"asof": "2024-03-12", "symbols": {"AAPL": "US:SEC#aapl"}}
    assert m["request"]["asof"] == "2024-03-12"


def test_asof_outside_identity_validity_is_refused(tmp_path):
    ids = StaticIdentityResolver([SymbolIdentity("AAPL", "US:SEC#old", "map-v1", "VERIFIED_PERMANENT_ID",
                                                 datetime(2016, 1, 1, tzinfo=UTC), datetime(2024, 3, 20, tzinfo=UTC),
                                                 "synthetic fixture")])
    run = _run(tmp_path, identities=ids)
    with pytest.raises(RequestValidationError, match="R1-03"):
        run.execute(_req(asof=date(2024, 6, 1)), chunk=timedelta(days=2))
    ok = _run(tmp_path / "b", identities=ids).execute(_req(asof=date(2024, 3, 12)), chunk=timedelta(days=2))
    assert ok["identity_asof_binding"]["symbols"] == {"AAPL": "US:SEC#old"}


def test_unresolved_symbol_is_recorded_not_guessed(tmp_path):
    ids = StaticIdentityResolver([SymbolIdentity("MSFT", "US:SEC#msft", "map-v1", "VERIFIED_PERMANENT_ID",
                                                 datetime(2016, 1, 1, tzinfo=UTC), None, "synthetic fixture")])
    m = _run(tmp_path, identities=ids).execute(_req(asof=date(2024, 3, 12)), chunk=timedelta(days=2))
    assert m["identity_asof_binding"]["symbols"] == {"AAPL": "UNRESOLVED"}
    assert m["status"] != "COMPLETE"
