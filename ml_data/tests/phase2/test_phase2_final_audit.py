"""Regression tests for the Phase 2 Cohort 1 final audit (synthetic fixtures only; no local market data needed).

Covers: accounting, the five primary exclusion reasons, the cost formula and its components, net-R arithmetic, the
audit-only binary split, timeout split, counterfactual identity / disjointness / PnL, the eight missing-input windows,
JNJ quarantine, halts vs provider gaps, fold membership + aggregates, holdout sealing and the report-claims guard.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import json
from decimal import Decimal as Dd
from pathlib import Path

import pytest

from ml_data.phase2 import final_audit as FA
from ml_data.phase2 import final_audit_crosscheck as XC
from ml_data.phase2 import final_audit_report as FR
from ml_data.phase2 import quality_restrictions as QR

FOLD_STARTS = ["2023-01-01", "2023-02-01", "2023-03-01", "2023-04-01", "2023-05-01", "2023-06-01", "2023-07-01"]
HOLDOUT = "2026-01-01T00:00:00+00:00"


def iso(d: str, hm: str = "15:00") -> str:
    return f"{d}T{hm}:00+00:00"


def trade(cid, sym, date, side, entry, exit_, stop, reason, **extra):
    """Independent test-side builder of a ledger record (spread 1 bp + slippage 1 bp of each fill, no fees)."""
    e, x, s = Dd(entry), Dd(exit_), Dd(stop)
    risk = abs(e - s)
    g = (x - e) if side == "long" else (e - x)
    comp = e / Dd(10000) + x / Dd(10000)
    tot = comp + comp
    net = g - tot
    state = "TIMEOUT" if reason == "TIMEOUT" else "POSITIVE" if net > 0 else "NEGATIVE" if net < 0 else "NEUTRAL"
    rec = {"candidate_id": cid, "symbol": sym, "trading_date": date, "decision_ts_utc": iso(date),
           "label_available_ts_utc": iso(date, "16:00"), "side": side, "entry_price": entry, "exit_price": exit_,
           "stop_loss": stop, "risk_per_share": str(risk), "gross_pnl_per_share": str(g),
           "spread_cost_per_share": str(comp), "slippage_cost_per_share": str(comp), "commission_per_share": "0.0000",
           "other_fees_per_share": "0.0000", "total_cost_per_share": str(tot), "net_pnl_per_share": str(net),
           "gross_r": str(g / risk), "spread_cost_r": str(comp / risk), "slippage_cost_r": str(comp / risk),
           "commission_r": "0", "other_fees_r": "0", "cost_r": str(tot / risk), "net_r": str(net / risk),
           "exit_reason": reason, "outcome_state": state, "source": "SIMULATED_HISTORICAL_SCANNER_CANDIDATE"}
    rec.update(extra)
    return rec


def cand(cid, sym, date, part="DEVELOPMENT", side="long", missing=None, wstart=None, **kw):
    return {"candidate_id": cid, "symbol": sym, "trading_date": date, "decision_ts_utc": iso(date),
            "decision_bar_start_utc": iso(date, "14:55"), "partition": part, "side": side,
            "input_window_missing_bars": missing or {}, "source_5m": {"window_start_date": wstart or date}, **kw}


TRADES = [("long", "100", "102", "99", "TARGET"), ("long", "100", "99", "99", "STOP"),
          ("short", "50", "49.5", "51", "TIMEOUT"), ("long", "200", "199.98", "198", "TIMEOUT"),
          ("short", "80", "78", "81", "TARGET"), ("long", "30", "29.4", "29.4", "STOP")]
EXCL = ["RR_BELOW_MIN_AT_ENTRY", "ENTRY_AT_OR_AFTER_FLAT_TIME", "NO_NEXT_BAR_IN_SESSION", "RR_BELOW_MIN_AT_ENTRY",
        "LEVEL_REVALIDATION_FAILED", "ADVERSE_GAP_EXCEEDS_MAX"]


def world():
    """12 development candidates (one executed + one excluded per fold), 2 sealed holdout candidates, 4 counterfactuals
    (3 simulated + 1 NOT_SIMULATABLE), one verified-halt window and one provider-gap window."""
    cands, outs, ledger, cfs = [], [], [], []
    for i, (side, e, x, s, reason) in enumerate(TRADES):
        d = f"2023-0{i + 1}-10"
        tid, xid = f"T{i}", f"X{i}"
        miss = {"VERIFIED_MARKET_WIDE_HALT": 2} if i == 0 else None
        cands.append(cand(tid, "AAA", d, side=side, missing=miss, wstart="2023-01-04" if i == 0 else None))
        t = trade(tid, "AAA", d, side, e, x, s, reason)
        ledger.append(t)
        outs.append(dict(t))
        xr = EXCL[i]
        kw = {}
        if xr == "LEVEL_REVALIDATION_FAILED":
            kw = {"feature_snapshot": {"sweep_low": "99.00", "sweep_high": "101.00"},
                  "pools_snapshot_active": [{"formed_index": 1, "pool_id": "p1", "price": "100.005", "side": "BSL",
                                             "status": "ACTIVE"}]}
        cands.append(cand(xid, "BBB", d, missing={"PROVIDER_DATA_GAP": 3} if i == 1 else None,
                          wstart="2023-02-04" if i == 1 else None, **kw))
        outs.append({"candidate_id": xid, "symbol": "BBB", "trading_date": d, "decision_ts_utc": iso(d), "side": "long",
                     "outcome_state": "EXCLUDED", "outcome_reason": xr, "detail": {"message": xr}})
        if xr in FA.COUNTERFACTUAL_REASONS:
            if xr == "LEVEL_REVALIDATION_FAILED":
                cfs.append({"candidate_id": xid, "symbol": "BBB", "decision_ts_utc": iso(d), "side": "long",
                            "counterfactual_of": xr, "outcome_state": "NOT_SIMULATABLE", "source": FA.CF_SOURCE,
                            "executable_entry_price": "100.00",
                            "outcome_reason": "V6 exit rejected: target 100.00 is on the wrong side of executable entry 100.00"})
            else:
                cfs.append(trade(xid, "BBB", d, "long", "40", "41" if i != 3 else "39.5", "39.5",
                                 "TARGET" if i != 3 else "STOP", counterfactual_of=xr, source=FA.CF_SOURCE))
    for j in range(2):
        hid = f"H{j}"
        cands.append(cand(hid, "CCC", "2026-02-02", part="FINAL_HOLDOUT_SEALED"))
        outs.append({"candidate_id": hid, "symbol": "CCC", "trading_date": "2026-02-02", "decision_ts_utc": iso("2026-02-02"),
                     "side": "long", "setup": "v6_smc_long", "simulator_version": "x", "outcome_state": "SEALED_HOLDOUT",
                     "outcome_reason": "FINAL_HOLDOUT_SEALED"})
    cls = [{"symbol": "AAA", "trading_date": "2023-01-05", "timestamp_start_utc": iso("2023-01-05", f"18:{m:02d}"),
            "classification": "VERIFIED_MARKET_WIDE_HALT", "trading_session": "REGULAR", "interval_id": "AAA_I1_0_1",
            "evidence_basis": "MWCB", "evidence_details": {"event_id": "MWCB_TEST_L1"}} for m in (0, 5)]
    cls += [{"symbol": "BBB", "trading_date": "2023-02-06", "timestamp_start_utc": iso("2023-02-06", f"15:{m:02d}"),
             "classification": "PROVIDER_DATA_GAP", "trading_session": "REGULAR", "interval_id": "BBB_I2_0_2",
             "evidence_basis": "provider", "evidence_details": {}} for m in (0, 5, 10)]
    cls.append({"symbol": "BBB", "trading_date": "2023-03-06", "timestamp_start_utc": iso("2023-03-06"),  # outside window
                "classification": "PROVIDER_DATA_GAP", "trading_session": "REGULAR", "interval_id": "BBB_I3_0_3",
                "evidence_basis": "provider", "evidence_details": {}})
    folds = {"protocol": {"final_holdout_start_utc": HOLDOUT},
             "folds": [{"fold_index": i, "window": {"train_start": iso("2020-01-01", "00:00"), "train_end": iso(FOLD_STARTS[i], "00:00"),
                                                    "val_start": iso(FOLD_STARTS[i], "00:00"), "val_end": iso(FOLD_STARTS[i], "00:00"),
                                                    "test_start": iso(FOLD_STARTS[i], "00:00"),
                                                    "test_end": iso(FOLD_STARTS[i + 1], "00:00")}} for i in range(6)]}
    return {"cands": cands, "outcomes": outs, "ledger": ledger, "cfs": cfs, "cls": cls, "folds": folds}


def dev_outcomes(w):
    dev = {c["candidate_id"] for c in w["cands"] if c["partition"] == "DEVELOPMENT"}
    return [o for o in w["outcomes"] if o["candidate_id"] in dev]


def child_folds(w):
    """Child fold artifacts built by hand: one trade per fold, so trade metrics are that trade's values."""
    out = {}
    for i, f in enumerate(w["folds"]["folds"]):
        t = w["ledger"][i]
        ids = sorted([f"T{i}", f"X{i}"])
        net = Dd(t["net_r"])
        out[i] = {"window": f["window"], "status": "COMPLETE", "counts": {"test": 2},
                  "test_candidate_ids_sha256": hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode()).hexdigest(),
                  "test_metrics": {"executed_trades": 1, "net_r": t["net_r"], "gross_r": t["gross_r"],
                                   "total_cost_r": t["cost_r"], "profit_factor": None if net > 0 else "0",
                                   "max_drawdown_r": "0" if net > 0 else str(-net)}}
    return out


# ------------------------------------------------------------------------------------- 1. accounting
def test_candidate_accounting_total_and_disjoint():
    w = world()
    acc = FA.candidate_accounting(w["cands"], w["outcomes"], w["ledger"])
    assert acc["problems"] == []
    assert acc["counts"] == {"development": 12, "executed": 6, "excluded": 6, "holdout": 2, "total": 14}
    assert acc["counts"]["executed"] + acc["counts"]["excluded"] + acc["counts"]["holdout"] == acc["counts"]["total"]
    bad = copy.deepcopy(w)
    bad["ledger"].append(dict(bad["ledger"][0]))  # duplicate ledger id
    assert any("duplicate ledger" in p for p in FA.candidate_accounting(bad["cands"], bad["outcomes"], bad["ledger"])["problems"])
    bad = copy.deepcopy(w)
    bad["ledger"].append(dict(bad["outcomes"][1], outcome_state="NEGATIVE"))  # excluded id in the ledger
    assert any("ledger ids" in p for p in FA.candidate_accounting(bad["cands"], bad["outcomes"], bad["ledger"])["problems"])


def test_official_benchmark_is_self_consistent():
    E = FA.EXPECTED
    a = E["accounting"]
    assert a["executed"] + a["excluded"] == a["development"] and a["development"] + a["holdout"] == a["total"] == 967
    assert sum(E["exclusions"].values()) == a["excluded"] == 617
    assert sum(E["primary_states"].values()) == a["executed"] == E["binary"]["TAKE"] + E["binary"]["SKIP"] == 215
    assert sum(E["timeout_split"].values()) == E["primary_states"]["TIMEOUT"] == 32
    assert sum(E["counterfactual_reasons"].values()) == sum(E["counterfactual_states"].values()) == 586
    assert sum(v for k, v in E["counterfactual_states"].items() if k != "NOT_SIMULATABLE") == 581
    assert E["counterfactual_reasons"]["RR_BELOW_MIN_AT_ENTRY"] == E["exclusions"]["RR_BELOW_MIN_AT_ENTRY"]
    assert sum(f[1] for f in E["folds"]) == E["oos"]["candidates"] == 410
    assert sum(f[2] for f in E["folds"]) == E["oos"]["executed_trades"] == 104


# ------------------------------------------------------------------------------------- 2. exclusion reasons
def test_all_five_primary_exclusion_reasons_counted_and_unknown_rejected():
    w = world()
    acc = FA.candidate_accounting(w["cands"], w["outcomes"], w["ledger"])
    assert set(FA.PRIMARY_EXCLUSION_REASONS) == {"RR_BELOW_MIN_AT_ENTRY", "ENTRY_AT_OR_AFTER_FLAT_TIME",
                                                 "NO_NEXT_BAR_IN_SESSION", "LEVEL_REVALIDATION_FAILED",
                                                 "ADVERSE_GAP_EXCEEDS_MAX"}
    assert acc["exclusion_reasons"] == {"RR_BELOW_MIN_AT_ENTRY": 2, "ENTRY_AT_OR_AFTER_FLAT_TIME": 1,
                                        "NO_NEXT_BAR_IN_SESSION": 1, "LEVEL_REVALIDATION_FAILED": 1,
                                        "ADVERSE_GAP_EXCEEDS_MAX": 1}
    bad = copy.deepcopy(w)
    bad["outcomes"][1]["outcome_reason"] = "SOMETHING_NEW"
    assert FA.candidate_accounting(bad["cands"], bad["outcomes"], bad["ledger"])["unknown_exclusion_reasons"] == ["SOMETHING_NEW"]


# ------------------------------------------------------------------------------------- 3/4. cost formula, net R
def test_cost_formula_components_and_net_r_by_hand():
    rec = {"candidate_id": "c", "side": "long", "entry_price": "100", "exit_price": "102", "stop_loss": "99",
           "risk_per_share": "1", "gross_pnl_per_share": "2", "spread_cost_per_share": "0.0202",
           "slippage_cost_per_share": "0.0202", "commission_per_share": "0", "other_fees_per_share": "0",
           "total_cost_per_share": "0.0404", "net_pnl_per_share": "1.9596", "gross_r": "2", "spread_cost_r": "0.0202",
           "slippage_cost_r": "0.0202", "commission_r": "0", "other_fees_r": "0", "cost_r": "0.0404",
           "net_r": "1.9596", "outcome_state": "POSITIVE", "exit_reason": "TARGET"}
    assert FA.check_trade(rec) == []
    e = FA.expected_trade_values(rec)
    assert e["total_cost_per_share"] == (Dd("100") + Dd("102")) * Dd("0.0002")
    assert e["spread_cost_per_share"] + e["slippage_cost_per_share"] == e["total_cost_per_share"]
    # a doubled single component (spread 2 bp, slippage 0) or a non-zero fee is refused
    doubled = dict(rec, spread_cost_per_share="0.0404", slippage_cost_per_share="0", spread_cost_r="0.0404",
                   slippage_cost_r="0")
    assert any("spread_cost_per_share" in p for p in FA.check_trade(doubled))
    assert any("commission" in p for p in FA.check_trade(dict(rec, commission_r="0.01")))
    # net R must equal (gross - cost) / risk
    assert any("net_r" in p for p in FA.check_trade(dict(rec, net_r="2")))
    short = trade("s", "Z", "2023-01-10", "short", "80", "78", "81", "TARGET")
    assert Dd(short["net_r"]) == (Dd("2") - Dd("158") * Dd("0.0002")) / Dd("1")
    assert FA.check_trade(short) == []


def test_simulator_cost_model_agrees_with_the_formula():
    cm = FA.actual_cost_model()
    for side, e, x in (("long", "100", "102"), ("short", "510.1914", "508.49"), ("long", "137.75", "138.01")):
        assert cm(side, Dd(e)) + cm("exit_" + side, Dd(x)) == (Dd(e) + Dd(x)) * Dd("0.0002")


# ------------------------------------------------------------------------------------- 5/6. binary + timeouts
def test_binary_target_uses_only_resolved_net_r():
    base = trade("b", "Z", "2023-01-10", "long", "100", "102", "99", "TARGET")
    assert FA.binary_target(base) == 1
    # gross R positive but costs make net R negative -> SKIP (never from gross R)
    tiny = trade("t", "Z", "2023-01-10", "long", "100", "100.01", "99", "TARGET")
    assert Dd(tiny["gross_r"]) > 0 > Dd(tiny["net_r"]) and FA.binary_target(tiny) == 0
    # exit reason TARGET does not force TAKE; net R decides
    assert FA.binary_target(dict(base, net_r="-0.1")) == 0
    assert FA.binary_target(dict(base, net_r="0")) == 0
    for st in ("AMBIGUOUS", "INVALID_DATA", "RIGHT_CENSORED", "EXCLUDED", "SEALED_HOLDOUT", "NOT_SIMULATABLE"):
        assert FA.binary_target(dict(base, outcome_state=st)) is None


def test_timeout_outcomes_split_by_net_r_sign():
    w = world()
    dev = {c["candidate_id"] for c in w["cands"] if c["partition"] == "DEVELOPMENT"}
    pr = FA.primary_reconciliation(w["ledger"], w["outcomes"], dev, FA.actual_cost_model())
    assert pr["problems"] == []
    assert pr["states"]["TIMEOUT"] == 2 and pr["timeout_split"] == {"positive": 1, "negative": 1, "zero": 0}
    assert pr["binary_audit_only"]["TAKE"] == 3 and pr["binary_audit_only"]["SKIP"] == 3
    to = [r for r in w["ledger"] if r["outcome_state"] == "TIMEOUT"]
    assert sorted(FA.binary_target(r) for r in to) == [0, 1]


# ------------------------------------------------------------------------------------- 7/8/9. counterfactuals
def test_counterfactual_total_is_simulated_plus_not_simulatable():
    w = world()
    cr = FA.counterfactual_reconciliation(w["cfs"], w["cands"], w["outcomes"], w["ledger"], FA.actual_cost_model())
    assert cr["problems"] == []
    assert cr["records"] == cr["simulated"] + cr["not_simulatable"] == 4 and cr["not_simulatable"] == 1
    assert cr["by_reason"] == {"RR_BELOW_MIN_AT_ENTRY": 2, "LEVEL_REVALIDATION_FAILED": 1, "ADVERSE_GAP_EXCEEDS_MAX": 1}
    ns = cr["not_simulatable_records"][0]
    assert ns["recomputed_reason"] == "TARGET_AT_OR_BEHIND_EXECUTABLE_ENTRY" and ns["consistent"]


def test_not_simulatable_reason_variants():
    c = {"side": "long", "feature_snapshot": {"sweep_low": "99.00"},
         "pools_snapshot_active": [{"formed_index": 1, "pool_id": "p", "price": "105", "side": "BSL", "status": "ACTIVE"}]}
    assert FA.not_simulatable_reason(c, Dd("100")) == "LEVELS_EXIST"
    assert FA.not_simulatable_reason(c, Dd("98.98")) == "ENTRY_AT_OR_BEYOND_STRUCTURAL_STOP"
    assert FA.not_simulatable_reason(dict(c, pools_snapshot_active=[]), Dd("100")) == "NO_ACTIVE_OPPOSING_POOL_BEYOND_ENTRY"


def test_counterfactual_ids_disjoint_from_primary_trades():
    w = world()
    bad = copy.deepcopy(w)
    bad["cfs"].append(trade("T0", "AAA", "2023-01-10", "long", "100", "102", "99", "TARGET",
                            counterfactual_of="RR_BELOW_MIN_AT_ENTRY", source=FA.CF_SOURCE))
    cr = FA.counterfactual_reconciliation(bad["cfs"], bad["cands"], bad["outcomes"], bad["ledger"], None)
    assert cr["overlap_with_executed_trades"] == 1 and any("overlap executed" in p for p in cr["problems"])
    bad = copy.deepcopy(w)
    bad["cfs"].pop(0)  # a rule rejection without its counterfactual
    assert any("rule-rejected" in p for p in FA.counterfactual_reconciliation(
        bad["cfs"], bad["cands"], bad["outcomes"], bad["ledger"], None)["problems"])


def test_counterfactual_pnl_reconciliation_detects_tampering():
    w = world()
    sim = [c for c in w["cfs"] if c["outcome_state"] != "NOT_SIMULATABLE"]
    m = FA.trade_metrics(sim)
    assert m["executed_trades"] == 3 and m["net_r"] == sum((Dd(c["net_r"]) for c in sim), Dd(0))
    bad = copy.deepcopy(w)
    bad["cfs"][0]["net_r"] = str(Dd(bad["cfs"][0]["net_r"]) + Dd("0.001"))
    cr = FA.counterfactual_reconciliation(bad["cfs"], bad["cands"], bad["outcomes"], bad["ledger"], None)
    assert any("net_r" in p for p in cr["problems"])


# ------------------------------------------------------------------------------------- 10/11/12. missing inputs
EIGHT = [("HD", "2020-03-10", "2020-03-04", "VERIFIED_MARKET_WIDE_HALT", 2, "2020-03-09", "RR_BELOW_MIN_AT_ENTRY"),
         ("UNH", "2020-03-16", "2020-03-10", "VERIFIED_MARKET_WIDE_HALT", 4, "2020-03-12", "RR_BELOW_MIN_AT_ENTRY"),
         ("AVGO", "2020-03-17", "2020-03-11", "VERIFIED_MARKET_WIDE_HALT", 4, "2020-03-12", "RR_BELOW_MIN_AT_ENTRY"),
         ("WMT", "2020-03-18", "2020-03-12", "VERIFIED_MARKET_WIDE_HALT", 6, "2020-03-16", None),
         ("V", "2020-03-19", "2020-03-13", "VERIFIED_MARKET_WIDE_HALT", 4, "2020-03-16", None),
         ("TSLA", "2020-03-23", "2020-03-17", "VERIFIED_MARKET_WIDE_HALT", 2, "2020-03-18", None),
         ("UNH", "2020-03-24", "2020-03-18", "VERIFIED_MARKET_WIDE_HALT", 2, "2020-03-18", "RR_BELOW_MIN_AT_ENTRY"),
         ("JNJ", "2021-10-27", "2021-10-21", "PROVIDER_DATA_GAP", 77, "2021-10-25", "RR_BELOW_MIN_AT_ENTRY")]


def eight_fixture():
    cands, outs, cls = [], [], []
    for k, (sym, d, ws, klass, n, gap_day, excl) in enumerate(EIGHT):
        cid = f"M{k}"
        cands.append(cand(cid, sym, d, missing={klass: n}, wstart=ws))
        outs.append({"candidate_id": cid, "outcome_state": "EXCLUDED" if excl else "NEGATIVE", "outcome_reason": excl})
        for b in range(n):
            cls.append({"symbol": sym, "trading_date": gap_day, "classification": klass, "trading_session": "REGULAR",
                        "timestamp_start_utc": f"{gap_day}T{13 + (30 + 5 * b) // 60:02d}:{(30 + 5 * b) % 60:02d}:00+00:00",
                        "interval_id": f"{sym}_{gap_day}_0_{b}", "evidence_basis": "x",
                        "evidence_details": {"event_id": f"MWCB_{gap_day}"} if klass != "PROVIDER_DATA_GAP" else {}})
    return cands, outs, cls


def test_eight_missing_input_records_and_classifications():
    cands, outs, cls = eight_fixture()
    executed = {c["candidate_id"] for c, o in zip(cands, outs) if o["outcome_state"] != "EXCLUDED"}
    mi = FA.missing_input_audit(cands, outs, executed, set(), cls, lambda c, starts: [])
    assert mi["problems"] == [] and mi["count"] == 8
    got = sorted((r["symbol"], r["trading_date"], next(iter(r["recorded_missing_bars"])), r["missing_bars"])
                 for r in mi["records"])
    assert got == sorted(FA.EXPECTED["missing_input"])
    assert mi["halt_bars"] == 24 and mi["provider_gap_bars"] == 77
    # a canonical bar at a "missing" timestamp is a problem, never silently accepted
    mi2 = FA.missing_input_audit(cands, outs, executed, set(), cls, lambda c, starts: starts[:1])
    assert len(mi2["problems"]) == 8


def test_jnj_provider_gap_is_quarantined_from_training():
    cands, outs, cls = eight_fixture()
    reg = QR.build_registry(cands, source={"test": True})
    QR.validate_registry(reg)
    jnj = next(c["candidate_id"] for c in cands if c["symbol"] == "JNJ")
    assert reg["quarantined_candidate_ids"] == [jnj]
    assert not QR.ml_training_eligible(jnj, reg)
    with pytest.raises(QR.QualityRestrictionError):
        QR.assert_training_eligible([cands[0]["candidate_id"], jnj], reg)
    QR.assert_training_eligible([c["candidate_id"] for c in cands if c["symbol"] != "JNJ"], reg)
    # the overlay never alters the candidate records
    assert cands == eight_fixture()[0]
    # a tampered registry (quarantine lifted without a new version) is refused
    lifted = dict(reg, quarantined_candidate_ids=[])
    with pytest.raises(QR.QualityRestrictionError):
        QR.ml_training_eligible(jnj, lifted)
    assert QR.build_registry(cands, source={"test": True}) == reg  # deterministic


def test_halts_are_not_provider_gaps():
    assert QR.classify_input_window({"VERIFIED_MARKET_WIDE_HALT": 4})[0] == QR.VERIFIED_MARKET_EVENT
    assert QR.classify_input_window({"VERIFIED_NO_TRADE": 1})[0] == QR.VERIFIED_MARKET_EVENT
    assert QR.classify_input_window({})[0] == QR.COMPLETE
    assert QR.classify_input_window({"PROVIDER_DATA_GAP": 77})[0] == QR.QUARANTINED
    assert QR.classify_input_window({"VERIFIED_MARKET_WIDE_HALT": 2, "PROVIDER_DATA_GAP": 1})[0] == QR.QUARANTINED
    assert QR.classify_input_window({"SOMETHING_UNKNOWN": 1})[0] == QR.QUARANTINED  # fail closed
    cands, outs, cls = eight_fixture()
    mi = FA.missing_input_audit(cands, outs, set(), set(), cls)
    assert [r["restriction_state"] for r in mi["records"] if r["symbol"] != "JNJ"] == [QR.VERIFIED_MARKET_EVENT] * 7
    # evidence that disagrees with the recorded class (halt recorded, provider gap in evidence) is flagged
    bad = [dict(r, classification="PROVIDER_DATA_GAP") if r["symbol"] == "HD" else r for r in cls]
    assert any(p.startswith("HD") for p in FA.missing_input_audit(cands, outs, set(), set(), bad)["problems"])


# ------------------------------------------------------------------------------------- 13. folds
def test_six_fold_membership_and_aggregates():
    w = world()
    fr = FA.fold_reconciliation(dev_outcomes(w), w["folds"], child_folds(w))
    assert fr["problems"] == []
    assert [f["test_candidates"] for f in fr["folds"]] == [2] * 6
    assert [f["metrics"]["executed_trades"] for f in fr["folds"]] == [1] * 6
    assert fr["oos_union"]["candidates"] == 12 and fr["oos_union"]["executed_trades"] == 6
    assert fr["oos_union"]["net_r"] == sum((Dd(t["net_r"]) for t in w["ledger"]), Dd(0))
    bad = child_folds(w)
    bad[3]["test_metrics"]["net_r"] = "0.5"
    assert any(p.startswith("fold 3") for p in FA.fold_reconciliation(dev_outcomes(w), w["folds"], bad)["problems"])
    ov = copy.deepcopy(w["folds"])
    ov["folds"][2]["window"]["test_start"] = ov["folds"][1]["window"]["test_start"]  # overlapping windows
    assert any("in test windows of folds" in p for p in FA.fold_reconciliation(dev_outcomes(w), ov, child_folds(w))["problems"])


def _gz(path: Path, rows):
    path.write_bytes(gzip.compress("".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")))
    return path


def _primary(w):
    dev = {c["candidate_id"] for c in w["cands"] if c["partition"] == "DEVELOPMENT"}
    return {"accounting": FA.candidate_accounting(w["cands"], w["outcomes"], w["ledger"]),
            "primary": FA.primary_reconciliation(w["ledger"], w["outcomes"], dev, None),
            "counterfactual": FA.counterfactual_reconciliation(w["cfs"], w["cands"], w["outcomes"], w["ledger"], None),
            "folds": FA.fold_reconciliation(dev_outcomes(w), w["folds"], child_folds(w)),
            "missing": FA.missing_input_audit(w["cands"], w["outcomes"], {r["candidate_id"] for r in w["ledger"]},
                                              {c["candidate_id"] for c in w["cfs"]}, w["cls"])}


def _xc(w, tmp_path):
    return XC.crosscheck(cands_path=_gz(tmp_path / "c.gz", w["cands"]), outcomes_path=_gz(tmp_path / "o.gz", w["outcomes"]),
                         ledger_path=_gz(tmp_path / "l.gz", w["ledger"]), cf_path=_gz(tmp_path / "f.gz", w["cfs"]),
                         fold_summary=w["folds"], classification=w["cls"])


def test_independent_crosscheck_agrees_and_detects_drift(tmp_path):
    w = world()
    prim = _primary(w)
    assert XC.compare(_xc(w, tmp_path), prim)["problems"] == []
    bad = copy.deepcopy(w)
    bad["ledger"][2]["net_r"] = str(Dd(bad["ledger"][2]["net_r"]) + Dd("1e-12"))
    assert XC.compare(_xc(bad, tmp_path), prim)["problems"]


# ------------------------------------------------------------------------------------- 14. holdout sealing
def test_holdout_sealing_invariants():
    w = world()
    hold = [o for o in w["outcomes"] if o["outcome_state"] == "SEALED_HOLDOUT"]
    assert FA.holdout_violations(hold, set(), set()) == []
    assert FA.holdout_violations([dict(hold[0], net_r="1.2")], set(), set())
    assert FA.holdout_violations([dict(hold[0], outcome_state="POSITIVE")], set(), set())
    assert FA.holdout_violations([dict(hold[0], decision_ts_utc=iso("2025-12-31"))], set(), set())
    assert FA.holdout_violations(hold, {hold[0]["candidate_id"]}, set())
    # fold reconciliation refuses holdout records and its membership never reaches 2026
    fr = FA.fold_reconciliation(w["outcomes"], w["folds"], child_folds(w))
    assert any("holdout" in p for p in fr["problems"])
    assert all(f["window"]["test_end"] < HOLDOUT for f in w["folds"]["folds"])


# ------------------------------------------------------------------------------------- 15. report claims
@pytest.mark.parametrize("claim", ["Phase 3 is approved.", "Phase 3 has been started", "We trained a LightGBM.",
                                   "We trained the baseline.", "The bot trained a model on Cohort 1.",
                                   "a profitable ML model", "The model is profitable.", "ready for deployment",
                                   "Strategy deployed to the VPS."])
def test_report_guard_rejects_training_or_profit_claims(claim):
    ok = "\n".join(FR.BOUNDARIES)
    assert FA.check_report_claims(ok) == []
    assert FA.check_report_claims(ok + "\n" + claim)


def test_report_guard_requires_boundary_statements():
    probs = FA.check_report_claims("Audit complete.")
    assert len(probs) == len(FA.REQUIRED_STATEMENTS)


def test_write_outputs_refuses_a_report_with_forbidden_claims(tmp_path, monkeypatch):
    monkeypatch.setattr(FR, "build_jsons", lambda res: {n: {} for n in FR.FILES})
    monkeypatch.setattr(FR, "render_markdown", lambda res, sha: "\n".join(FR.BOUNDARIES) + "\nThe model is profitable.")
    with pytest.raises(ValueError, match="report claims"):
        FR.write_outputs({}, out_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------------------------- test-run verdicts
KNOWN = next(iter(FA.KNOWN_OUT_OF_SCOPE_FAILURES))


def _junit(path: Path, cases):
    body = "".join(f'<testcase classname="{n.split("::")[0]}" name="{n.split("::")[1]}">'
                   + ('<failure message="x"/>' if bad else "") + "</testcase>" for n, bad in cases)
    fails = sum(1 for _, bad in cases if bad)
    path.write_text(f'<testsuites><testsuite tests="{len(cases)}" failures="{fails}" errors="0" skipped="0" time="1">'
                    f"{body}</testsuite></testsuites>", encoding="utf-8")
    return path


def _runs(tmp_path, full_cases, evidence_cases=None):
    ok = [("a.b::t1", False), ("a.b::t2", False)]
    paths = {"new-final-audit": _junit(tmp_path / "n.xml", ok),
             "related-phase2-labels-simulator-provenance": _junit(tmp_path / "r.xml", ok),
             "baseline-full-ml_data": _junit(tmp_path / "b.xml", ok),
             "full-ml_data": _junit(tmp_path / "f.xml", full_cases)}
    if evidence_cases is not None:
        paths[FA.KNOWN_OUT_OF_SCOPE_FAILURES[KNOWN]["evidence_run"]] = _junit(tmp_path / "e.xml", evidence_cases)
    tests = [FA.parse_junit(k, v) for k, v in paths.items()]
    return FA.junit_verdicts(tests, paths)


def test_full_suite_failure_needs_documentation_and_evidence(tmp_path):
    clean = _runs(tmp_path, [("a.b::t1", False), ("a.b::t2", False), ("a.b::t3", False)])
    assert clean["required_ok"] and clean["full_ok"]
    documented = _runs(tmp_path, [("a.b::t1", False), ("a.b::t2", False), (KNOWN, True)], [(KNOWN, False)])
    assert documented["full_ok"] and KNOWN in documented["full"]["documented_failures"]
    no_evidence = _runs(tmp_path, [("a.b::t1", False), ("a.b::t2", False), (KNOWN, True)])
    assert not no_evidence["full_ok"] and no_evidence["full"]["undocumented_failures"] == [KNOWN]
    unknown = _runs(tmp_path, [("a.b::t1", False), ("a.b::t2", False), ("x.y::boom", True)], [(KNOWN, False)])
    assert not unknown["full_ok"] and unknown["full"]["undocumented_failures"] == ["x.y::boom"]
    regression = _runs(tmp_path, [("a.b::t1", False), ("a.b::t2", True)], [(KNOWN, False)])
    assert not regression["full_ok"]
