"""Stage 0 S0-R02: canonical single-use holdout ledger routing (fail-closed).

Never touches the real CANONICAL_HOLDOUT_LEDGER_PATH file: every canonical-path case either classifies the path
purely (no I/O) or must raise before any ledger is opened.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from ml_data.labels import LabelConfig
from ml_data.models.pipeline_e2e import (
    CANONICAL_HOLDOUT_LEDGER_PATH,
    HOLDOUT_LEDGER_KIND_CANONICAL,
    HOLDOUT_LEDGER_KIND_DIAGNOSTIC,
    HOLDOUT_LEDGER_KIND_ISOLATED_TEST,
    classify_holdout_ledger,
    run_end_to_end_ml_research_pipeline,
)
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    SplitStrategy,
    ValidationProtocolConfig,
)
from ml_data.research.exceptions import ValidationProtocolError
from ml_data.simulator import CostProfile
from ml_data.tests.models.test_p0c_identity_outcomes_oof import _persist_verified_multi_instrument
from ml_data.tests.predictions.test_prediction_contract import long_kw, make

UTC = timezone.utc
CANON = str(CANONICAL_HOLDOUT_LEDGER_PATH)
_CANON_EXISTED_BEFORE = CANONICAL_HOLDOUT_LEDGER_PATH.exists()


def _classify(path, *, diag=False, isolated=False):
    return classify_holdout_ledger(path, unsafe_diagnostic_mode=diag, isolated_test_ledger=isolated)


# ------------------------------------------------------------------ positive
def test_canonical_run_on_canonical_path_is_canonical() -> None:
    assert _classify(CANON) == HOLDOUT_LEDGER_KIND_CANONICAL


def test_isolated_test_ledger_on_tmp_path_is_isolated(tmp_path: Path) -> None:
    assert _classify(str(tmp_path / "l.sqlite3"), isolated=True) == HOLDOUT_LEDGER_KIND_ISOLATED_TEST


def test_diagnostic_on_tmp_path_is_diagnostic(tmp_path: Path) -> None:
    assert _classify(str(tmp_path / "l.sqlite3"), diag=True) == HOLDOUT_LEDGER_KIND_DIAGNOSTIC


# ------------------------------------------------------------------ negative
def test_canonical_run_with_fresh_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValidationProtocolError, match="must use CANONICAL_HOLDOUT_LEDGER_PATH"):
        _classify(str(tmp_path / "fresh_ledger.sqlite3"))


@pytest.mark.parametrize("bad", [None, "", "   "])
def test_missing_path_is_refused(bad) -> None:
    for kw in ({}, {"isolated": True}, {"diag": True}):
        with pytest.raises(ValidationProtocolError, match="explicit persistent holdout_ledger_path"):
            _classify(bad, **kw)


def test_isolated_flag_on_canonical_path_is_refused() -> None:
    with pytest.raises(ValidationProtocolError, match="isolated_test_ledger=True cannot target"):
        _classify(CANON, isolated=True)


def test_diagnostic_on_canonical_path_is_refused() -> None:
    with pytest.raises(ValidationProtocolError, match="unsafe_diagnostic_mode cannot write"):
        _classify(CANON, diag=True)


# ------------------------------------------------------------------ adversarial
def _canonical_aliases():
    p = CANONICAL_HOLDOUT_LEDGER_PATH
    aliases = [str(p.parent / ".." / p.parent.name / p.name), str(p.parent / "." / p.name)]
    if os.name == "nt":  # case-insensitive filesystem
        aliases += [str(p).upper(), str(p).lower(), str(p).replace("\\", "/")]
    return aliases


@pytest.mark.parametrize("alias", _canonical_aliases())
def test_canonical_aliases_cannot_be_used_as_isolated_or_diagnostic(alias: str) -> None:
    assert _classify(alias) == HOLDOUT_LEDGER_KIND_CANONICAL
    with pytest.raises(ValidationProtocolError):
        _classify(alias, isolated=True)
    with pytest.raises(ValidationProtocolError):
        _classify(alias, diag=True)


def test_symlink_to_canonical_cannot_be_used_as_isolated(tmp_path: Path) -> None:
    link = tmp_path / "innocent.sqlite3"
    try:
        os.symlink(CANON, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")
    with pytest.raises(ValidationProtocolError):
        _classify(str(link), isolated=True)
    assert _classify(str(link)) == HOLDOUT_LEDGER_KIND_CANONICAL


@pytest.mark.parametrize("truthy", ["True", "yes", 1, 1.0, object()])
def test_non_bool_isolated_flag_is_refused(tmp_path: Path, truthy) -> None:
    with pytest.raises(ValidationProtocolError, match="isolated_test_ledger must be a bool"):
        _classify(str(tmp_path / "l.sqlite3"), isolated=truthy)


@pytest.mark.parametrize("truthy", ["True", 1])
def test_non_bool_diagnostic_flag_is_refused(tmp_path: Path, truthy) -> None:
    with pytest.raises(ValidationProtocolError, match="unsafe_diagnostic_mode must be a bool"):
        _classify(str(tmp_path / "l.sqlite3"), diag=truthy)


# ------------------------------------------------------------------ pipeline integration (synthetic only)
def _inputs(tmp_path: Path):
    art_path, bars_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"),
                     spread_half_bps=D("0.5"))
    lcfg = LabelConfig(config_id="tb_r02", config_version="1.0.0", method="TRIPLE_BARRIER", horizons_bars=(1,),
                       take_profit_bps=D("40"), stop_loss_bps=D("35"), side="LONG", cost_profile=cp)
    contract = ExecutionAssumptionContract(contract_version=LABEL_EXECUTION_CONTRACT_VERSION, label_config=lcfg,
                                           cost_profile=cp, cost_profile_sha256=compute_cost_profile_sha256(cp))
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION, split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18), val_window=timedelta(minutes=45), test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45), embargo_delta=timedelta(minutes=10), min_train_samples=16,
        min_val_samples=4, min_test_samples=4, min_trades_for_eval=1,
        final_holdout_start_utc=datetime(2024, 1, 4, 19, 0, tzinfo=UTC))
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"), max_brier_score=D("0.5"), max_ece=D("0.5"),
        min_oos_positive_folds_ratio=D("0.5"), min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.1"),
        max_drawdown_r=D("10.0"), min_regimes_profitable=1, min_trades=1)
    p = make(long_kw())
    policy = DecisionPolicyArtifact(decision_policy_id=p.model.decision_policy_id,
                                    decision_policy_version=p.model.decision_policy_version,
                                    artifact_sha256=p.model.decision_policy_artifact_sha256,
                                    effective_from_utc=p.model.decision_policy_effective_from_utc)
    return dict(candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h, label_config=lcfg,
                execution_contract=contract, protocol_config=vcfg, thresholds=thresholds, policy_artifact=policy,
                dataset_id="multi_p0c_pilot", validation_artifact=art_path)


def test_pipeline_refuses_fresh_ledger_before_any_computation(tmp_path: Path) -> None:
    kw = _inputs(tmp_path)
    out_dir = tmp_path / "exp_fresh"
    fresh = tmp_path / "attacker_fresh_ledger.sqlite3"
    with pytest.raises(ValidationProtocolError, match="must use CANONICAL_HOLDOUT_LEDGER_PATH"):
        run_end_to_end_ml_research_pipeline(**kw, run_id="r02-fresh", output_dir=str(out_dir),
                                            holdout_ledger_path=str(fresh))
    assert not fresh.exists()
    assert not out_dir.exists()  # refused before any artifact was written


def test_pipeline_refuses_isolated_flag_on_canonical_path(tmp_path: Path) -> None:
    kw = _inputs(tmp_path)
    with pytest.raises(ValidationProtocolError, match="isolated_test_ledger=True cannot target"):
        run_end_to_end_ml_research_pipeline(**kw, run_id="r02-iso-canon", output_dir=str(tmp_path / "o"),
                                            holdout_ledger_path=CANON, isolated_test_ledger=True)
    assert CANONICAL_HOLDOUT_LEDGER_PATH.exists() == _CANON_EXISTED_BEFORE


def test_pipeline_isolated_run_records_ledger_kind(tmp_path: Path) -> None:
    kw = _inputs(tmp_path)
    out_dir = tmp_path / "exp_iso"
    rep = run_end_to_end_ml_research_pipeline(**kw, run_id="r02-iso", output_dir=str(out_dir),
                                              holdout_ledger_path=str(tmp_path / "iso.sqlite3"),
                                              isolated_test_ledger=True)
    assert rep.holdout_evaluated is True
    doc = json.loads((out_dir / "ml_evaluation_report.json").read_text("utf-8"))
    assert doc["holdout_ledger_kind"] == HOLDOUT_LEDGER_KIND_ISOLATED_TEST
    assert CANONICAL_HOLDOUT_LEDGER_PATH.exists() == _CANON_EXISTED_BEFORE
