"""Sample-size / power analysis for the prospective confirmation (design evidence = Phase 3.1, outcomes never new).

Model: the AUC estimator's standard error under clustering is SE_c(N) = SE_c(n_hist) x sqrt(n_hist / N), with
SE_c(n_hist) read from the Phase 3.1 session-cluster bootstrap CI (half-width / 1.96). The design effect versus the
Hanley-McNeil IID standard error is reported and floored at 1 (clustering never assumed to help). The family of three
one-sided tests is planned with Bonferroni alpha = q / 3 (BH is at least as powerful, so the plan is conservative).
Required N: delta / SE_c(N) >= z(1 - alpha) + z(power).
"""
from __future__ import annotations

import math
from typing import Any, Dict, Mapping, Sequence

from scipy.stats import norm

from . import spec as S


def hanley_mcneil_se(auc: float, n1: int, n0: int) -> float:
    q1, q2 = auc / (2 - auc), 2 * auc * auc / (1 + auc)
    return math.sqrt((auc * (1 - auc) + (n1 - 1) * (q1 - auc * auc) + (n0 - 1) * (q2 - auc * auc)) / (n1 * n0))


def required_n(delta: float, se_hist: float, n_hist: int, alpha: float, power: float) -> int:
    z = norm.ppf(1 - alpha) + norm.ppf(power)
    return int(math.ceil(n_hist * (se_hist * z / delta) ** 2))


def power_at(n: int, delta: float, se_hist: float, n_hist: int, alpha: float) -> float:
    if n <= 0:
        return 0.0
    se = se_hist * math.sqrt(n_hist / n)
    return float(norm.cdf(delta / se - norm.ppf(1 - alpha)))


def analyse(assoc: Mapping[str, Mapping[str, Any]], rows_per_year: Mapping[str, int],
            accrual_years: Sequence[str]) -> Dict[str, Any]:
    alpha = S.FDR_Q / len(S.PRIMARY_NAMES)
    per: Dict[str, Any] = {}
    for f in S.PRIMARY_FEATURES:
        st = assoc[f["name"]]
        auc, (lo, hi) = st["auc"], st["auc_ci95_day_cluster"]
        n1, n0 = int(st["n_take"]), int(st["n_skip"])
        n = n1 + n0
        se_c = (hi - lo) / (2 * 1.96)
        se_i = hanley_mcneil_se(auc, n1, n0)
        deff = (se_c / se_i) ** 2
        se_plan = se_i * math.sqrt(max(deff, 1.0))
        delta = f["direction"] * (auc - 0.5)
        sens = []
        for shrink in (1.0, 0.75, 0.5, 0.25):
            for pw in (0.8, 0.9):
                sens.append({"effect_shrinkage": shrink, "assumed_delta_auc": delta * shrink, "power": pw,
                             "required_n": required_n(delta * shrink, se_plan, n, alpha, pw)})
        per[f["name"]] = {"historical_auc": auc, "historical_delta": delta, "historical_n": n,
                          "historical_take_share": n1 / n, "se_cluster_hist": se_c, "se_iid_hist": se_i,
                          "design_effect": deff, "design_effect_used": max(deff, 1.0), "se_planning_hist": se_plan,
                          "required_n_at_observed_effect": required_n(delta, se_plan, n, alpha, S.POWER_TARGET),
                          "minimum_detectable_delta_at_target": None, "sensitivity": sens}
    target = max(v["required_n_at_observed_effect"] for v in per.values())
    z = norm.ppf(1 - alpha) + norm.ppf(S.POWER_TARGET)
    for v in per.values():
        v["minimum_detectable_delta_at_target"] = v["se_planning_hist"] * math.sqrt(v["historical_n"] / target) * z
    years = [str(y) for y in accrual_years]
    rate = sum(rows_per_year[y] for y in years) / len(years)
    horizon_years = S.MAX_HORIZON_DAYS / 365.25
    expected = int(rate * horizon_years)
    pw_h = {k: power_at(expected, v["historical_delta"], v["se_planning_hist"], v["historical_n"], alpha)
            for k, v in per.items()}
    years_needed = target / rate
    return {
        "method": __doc__.strip(), "family_size": len(S.PRIMARY_NAMES), "planning_alpha_one_sided": alpha,
        "power_target": S.POWER_TARGET, "per_feature": per,
        "frozen_target_n": target,
        "target_rule": "max over the three features of the N giving 80 % power at the Phase 3.1 point estimate "
                       "(no shrinkage) with Bonferroni alpha = q/3 one-sided and design effect >= 1",
        "accrual": {"basis": "resolved primary trades per calendar year in the Phase 3 V1 labelled dataset (Phase 2 "
                             "full universe, 93 equities; identity columns only)",
                    "rows_per_year": dict(rows_per_year), "years_used": years, "expected_per_year": rate,
                    "expected_at_max_horizon": expected, "years_to_reach_target": years_needed},
        "power_at_max_horizon_if_historical_effect_true": pw_h,
        "class_balance_expected": {"take_share": sum(v["historical_take_share"] for v in per.values()) / len(per),
                                   "min_class_count_required": S.MIN_CLASS_COUNT},
        "feasibility": {
            "practical": years_needed <= horizon_years,
            "statement": (f"At the historical accrual of {rate:.0f} resolved primary trades per year the frozen "
                          f"target of {target} needs about {years_needed:.1f} years; the {S.MAX_HORIZON_DAYS}-day "
                          f"maximum horizon is expected to yield about {expected} trades. Unless the owner amends the "
                          "protocol (new numbered pre-registration before any prospective association statistic), "
                          "the pre-registered outcome at the horizon is INCOMPLETE — INSUFFICIENT PROSPECTIVE SAMPLE. "
                          "The requirement was NOT lowered to fit the horizon."),
        },
    }
