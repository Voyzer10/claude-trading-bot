"""Phase 2.4 Workstream F (OD-1, R2-15): legacy $0.01 tick fails closed in execution paths, not in raw archival."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from ml_data.calendars import build_verified_us_equity_calendar
from ml_data.instruments import InstrumentRegistry
from ml_data.simulator import ExecutionSimulator, OrderIntent, OrderSide, OrderType, SimulationConfig
from ml_data.simulator.exceptions import SimulatorConfigError, UnverifiedTickSimulationError
from ml_data.simulator.tick_policy import (
    UnverifiedTickError,
    require_legacy_tick_ref,
    tick_source_verified,
)
from ml_data.tests.simulator.test_simulator import _make_equity, _us_bars_sequence, _zero_cost


def _setup(provenance):
    reg = InstrumentRegistry(":memory:")
    inst = reg.register(_make_equity())
    bars = _us_bars_sequence(inst)
    intent = OrderIntent(order_id="o1", instrument_id=inst.instrument_id, side=OrderSide.BUY,
                         order_type=OrderType.MARKET, quantity=Decimal("1"), decision_ts_utc=bars[0].timestamp_end_utc)
    kw = {} if provenance is None else {"data_provenance": provenance}
    cfg = SimulationConfig(config_id="od1", initial_cash=Decimal("10000"), cost_profile=_zero_cost(),
                           enforce_intraday_cutoff=False, **kw)
    sim = ExecutionSimulator(config=cfg, registry=reg, calendar=build_verified_us_equity_calendar())
    return sim, bars, intent


@pytest.mark.parametrize("prov", [None, "UNDECLARED", "REAL"])
def test_non_synthetic_run_with_legacy_tick_is_refused(prov):
    sim, bars, intent = _setup(prov)
    with pytest.raises(UnverifiedTickSimulationError, match="OD-1"):
        sim.run(bars, [intent])


def test_synthetic_run_is_unaffected():
    sim, bars, intent = _setup("SYNTHETIC")
    assert len(sim.run(bars, [intent]).fills) == 1


def test_primary_source_tick_reference_is_accepted_for_real_data():
    sim, bars, intent = _setup("REAL")
    orig = sim.spec_resolver.resolve
    sim.spec_resolver.resolve = lambda iid, ts: replace(orig(iid, ts),
                                                        tick_size_source="PRIMARY_SOURCE_VERIFIED:TEST-REF")
    assert len(sim.run(bars, [intent]).fills) == 1


def test_tick_source_forms_and_invalid_provenance():
    assert tick_source_verified("PRIMARY_SOURCE_VERIFIED:SEC-REL-34-xxxx")
    for bad in (None, "", "PRIMARY_SOURCE_VERIFIED:", "LEGACY_DEFAULT", "primary_source_verified:x"):
        assert not tick_source_verified(bad)
    with pytest.raises(SimulatorConfigError):
        SimulationConfig(config_id="x", initial_cash=Decimal("1"), cost_profile=_zero_cost(), data_provenance="MAYBE")
    with pytest.raises(UnverifiedTickError):
        require_legacy_tick_ref("  ", context="t")
    assert require_legacy_tick_ref(" ARCHIVED-RUN-1 ", context="t") == "ARCHIVED-RUN-1"


def test_phase2_cli_simulation_refuses_without_a_legacy_tick_reference(monkeypatch, capsys):
    from ml_data.phase2 import full_universe_run as fur
    from ml_data.phase2 import run as p2

    def boom(*a, **k):
        raise AssertionError("simulation must not start")
    monkeypatch.setattr(p2, "official_run", boom)
    monkeypatch.setattr(fur, "run_simulation", boom)
    monkeypatch.chdir(p2.REPO)
    assert p2.main(["run"]) == 2
    assert fur.main(["simulate"]) == 2
    assert "OD-1" in capsys.readouterr().err
