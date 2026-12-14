"""Pure-Python live verification metrics: rolling ROC-AUC, paper bps P&L, calibration, and PSI drift."""
from __future__ import annotations

import bisect
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import IEX_VS_SIP_FEATURES, parse_iso_utc
from .registry import DeployedModel

# Standard-normal decile cutoffs (10 equal-mass 10% expected bins under N(0, 1) training standardization).
Z_DECILE_EDGES: Tuple[float, ...] = (
    -1.2815515655,
    -0.8416212335,
    -0.5244005127,
    -0.2533471031,
    0.0,
    0.2533471031,
    0.5244005127,
    0.8416212335,
    1.2815515655,
)

COST_HURDLE_BPS = 4.0
DEFAULT_PSI_MIN_SAMPLES = 50
SPARSE_EVENT_FEATURES = frozenset({"smc_bos_choch", "smc_liq_sweep", "smc_fvg"})


def binary_roc_auc(y_true: Sequence[int], y_score: Sequence[float]) -> Optional[float]:
    """Exact tie-aware Mann-Whitney U ROC-AUC in pure Python; None if only one class is present."""
    if len(y_true) != len(y_score) or not y_true:
        return None
    n_pos = sum(1 for y in y_true if y == 1)
    n_neg = len(y_true) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None

    paired = sorted(zip(y_score, y_true), key=lambda item: item[0])
    rank_sum_pos = 0.0
    i = 0
    n = len(paired)
    while i < n:
        j = i + 1
        val = paired[i][0]
        while j < n and paired[j][0] == val:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)  # 1-based average rank for ties
        pos_in_tie = sum(1 for k in range(i, j) if paired[k][1] == 1)
        rank_sum_pos += pos_in_tie * avg_rank
        i = j

    u_stat = rank_sum_pos - (n_pos * (n_pos + 1)) / 2.0
    return float(u_stat / (n_pos * n_neg))


def _compute_calibration_bins(records: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[float]]:
    edges = [(0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0)]
    bins: List[Dict[str, Any]] = []
    ece = 0.0
    total = len(records)
    for lo, hi in edges:
        in_bin = [
            r for r in records
            if (lo <= float(r["confidence"]) < hi) or (hi == 1.0 and abs(float(r["confidence"]) - 1.0) < 1e-9)
        ]
        cnt = len(in_bin)
        if cnt == 0:
            bins.append({"bin": [lo, hi], "count": 0, "avg_conf": None, "avg_acc": None})
            continue
        avg_conf = sum(float(r["confidence"]) for r in in_bin) / cnt
        avg_acc = sum(1.0 for r in in_bin if int(r["pred_class"]) == int(r["actual_class"])) / cnt
        ece += (cnt / total) * abs(avg_acc - avg_conf)
        bins.append({
            "bin": [lo, hi],
            "count": cnt,
            "avg_conf": round(avg_conf, 6),
            "avg_acc": round(avg_acc, 6),
        })
    return bins, (round(ece, 6) if total > 0 else None)


def _window_metrics(
    matched: Sequence[Mapping[str, Any]],
    *,
    bt_dir_auc: Optional[float],
    bt_move_auc: Optional[float],
    cost_hurdle_bps: float = COST_HURDLE_BPS,
) -> Dict[str, Any]:
    n = len(matched)
    if n == 0:
        return {
            "settled_count": 0,
            "moved_count": 0,
            "up_count": 0,
            "down_count": 0,
            "flat_count": 0,
            "accuracy": None,
            "direction_auc_moved": None,
            "moved_vs_flat_auc": None,
            "backtest_direction_auc": bt_dir_auc,
            "backtest_moved_vs_flat_auc": bt_move_auc,
            "direction_auc_delta": None,
            "moved_vs_flat_auc_delta": None,
            "direction_warning": False,
            "volatility_warning": False,
            "warning_reason": None,
            "top5_count": 0,
            "top5_gross_bps": None,
            "cost_hurdle_bps": cost_hurdle_bps,
            "top5_excess_vs_hurdle_bps": None,
            "buy_hold_bps": None,
            "top5_vs_buy_hold_bps": None,
            "calibration_bins": _compute_calibration_bins(())[0],
            "ece": None,
        }

    acc = sum(1 for r in matched if int(r["pred_class"]) == int(r["actual_class"])) / n
    moved = [r for r in matched if int(r["actual_class"]) != 0]
    n_moved = len(moved)
    n_up = sum(1 for r in moved if int(r["actual_class"]) == 1)
    n_down = sum(1 for r in moved if int(r["actual_class"]) == -1)
    n_flat = n - n_moved

    moved_auc = binary_roc_auc(
        [1 if int(r["actual_class"]) != 0 else 0 for r in matched],
        [float(r["move_prob"]) for r in matched],
    )

    dir_auc: Optional[float] = None
    if n_up > 0 and n_down > 0:
        dir_scores: List[float] = []
        dir_labels: List[int] = []
        for r in moved:
            pu = float(r["p_up"])
            pd = float(r["p_down"])
            denom = pu + pd
            dir_scores.append((pu / denom) if denom > 0.0 else 0.5)
            dir_labels.append(1 if int(r["actual_class"]) == 1 else 0)
        dir_auc = binary_roc_auc(dir_labels, dir_scores)

    # Top 5% most confident directional calls (ranking by |P(UP) - P(DOWN)|)
    scored_returns: List[Tuple[float, float]] = []
    buy_returns: List[float] = []
    for r in matched:
        pu = float(r["p_up"])
        pd = float(r["p_down"])
        ret = float(r["forward_return_bps"])
        sign = 1.0 if pu >= pd else -1.0
        scored_returns.append((abs(pu - pd), sign * ret))
        buy_returns.append(ret)

    scored_returns.sort(key=lambda item: item[0], reverse=True)
    top5_k = max(1, int(round(0.05 * n))) if n >= 20 else n
    top5_slice = [item[1] for item in scored_returns[:top5_k]]
    top5_gross = sum(top5_slice) / len(top5_slice)
    buy_hold = sum(buy_returns) / n

    dir_delta = (dir_auc - bt_dir_auc) if (dir_auc is not None and bt_dir_auc is not None) else None
    vol_delta = (moved_auc - bt_move_auc) if (moved_auc is not None and bt_move_auc is not None) else None

    # Only raise collapse warning once enough settled samples exist (>= 20)
    dir_warn = bool(n_moved >= 20 and dir_auc is not None and bt_dir_auc is not None and dir_auc < (bt_dir_auc - 0.05))
    vol_warn = bool(n >= 20 and moved_auc is not None and bt_move_auc is not None and (moved_auc < (bt_move_auc - 0.06) or moved_auc < 0.55))

    reasons: List[str] = []
    if vol_warn and moved_auc is not None and bt_move_auc is not None:
        reasons.append(f"Moved-vs-flat AUC ({moved_auc:.3f}) fell below backtest ({bt_move_auc:.3f})")
    if dir_warn and dir_auc is not None and bt_dir_auc is not None:
        reasons.append(f"Direction AUC ({dir_auc:.3f}) fell below backtest ({bt_dir_auc:.3f})")

    cal_bins, ece = _compute_calibration_bins(matched)

    return {
        "settled_count": n,
        "moved_count": n_moved,
        "up_count": n_up,
        "down_count": n_down,
        "flat_count": n_flat,
        "accuracy": round(acc, 6),
        "direction_auc_moved": round(dir_auc, 6) if dir_auc is not None else None,
        "moved_vs_flat_auc": round(moved_auc, 6) if moved_auc is not None else None,
        "backtest_direction_auc": round(bt_dir_auc, 6) if bt_dir_auc is not None else None,
        "backtest_moved_vs_flat_auc": round(bt_move_auc, 6) if bt_move_auc is not None else None,
        "direction_auc_delta": round(dir_delta, 6) if dir_delta is not None else None,
        "moved_vs_flat_auc_delta": round(vol_delta, 6) if vol_delta is not None else None,
        "direction_warning": dir_warn,
        "volatility_warning": vol_warn,
        "warning_reason": "; ".join(reasons) if reasons else None,
        "top5_count": len(top5_slice),
        "top5_gross_bps": round(top5_gross, 3),
        "cost_hurdle_bps": cost_hurdle_bps,
        "top5_excess_vs_hurdle_bps": round(top5_gross - cost_hurdle_bps, 3),
        "buy_hold_bps": round(buy_hold, 3),
        "top5_vs_buy_hold_bps": round(top5_gross - buy_hold, 3),
        "calibration_bins": cal_bins,
        "ece": ece,
    }


def compute_scorecard(
    predictions: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    *,
    model_card: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Match settled outcomes back to predictions and compute 1d / 7d / all rolling evaluation metrics."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pred_by_id: Dict[str, Mapping[str, Any]] = {}
    pred_by_key: Dict[Tuple[str, str, str], Mapping[str, Any]] = {}
    for p in predictions:
        if p.get("status") != "SCORED":
            continue
        pid = p.get("prediction_id")
        if pid:
            pred_by_id[str(pid)] = p
        key = (str(p.get("symbol", "")), str(p.get("bar_ts", "")), str(p.get("model_id", "")))
        pred_by_key[key] = p

    matched_rows: List[Dict[str, Any]] = []
    for o in outcomes:
        if o.get("status") != "SETTLED":
            continue
        p = pred_by_id.get(str(o.get("prediction_id", "")))
        if p is None:
            key = (str(o.get("symbol", "")), str(o.get("bar_ts", "")), str(o.get("model_id", "")))
            p = pred_by_key.get(key)
        if p is None:
            continue
        settled_dt = parse_iso_utc(o.get("settled_at") or o.get("exit_bar_ts") or p.get("bar_ts"))
        matched_rows.append({
            "prediction_id": o.get("prediction_id") or p.get("prediction_id"),
            "symbol": p.get("symbol"),
            "bar_ts": p.get("bar_ts"),
            "settled_dt": settled_dt,
            "p_up": float(p["p_up"]),
            "p_down": float(p["p_down"]),
            "p_neutral": float(p["p_neutral"]),
            "move_prob": float(p.get("move_prob", 1.0 - float(p["p_neutral"]))),
            "pred_class": int(p["pred_class"]),
            "confidence": float(p["confidence"]),
            "actual_class": int(o["actual_class"]),
            "forward_return_bps": float(o["forward_return_bps"]),
        })

    bt_test = ((model_card or {}).get("backtest") or {}).get("test_2025") or {}
    bt_dir_auc = bt_test.get("direction_auc_moved")
    bt_move_auc = bt_test.get("moved_vs_flat_auc")
    cost_hurdle = float(((model_card or {}).get("backtest") or {}).get("cost_hurdle_bps", COST_HURDLE_BPS))

    cutoff_1d = now - timedelta(days=1)
    cutoff_7d = now - timedelta(days=7)

    rows_1d = [r for r in matched_rows if r["settled_dt"] is not None and r["settled_dt"] >= cutoff_1d]
    rows_7d = [r for r in matched_rows if r["settled_dt"] is not None and r["settled_dt"] >= cutoff_7d]

    return {
        "windows": {
            "1d": _window_metrics(rows_1d, bt_dir_auc=bt_dir_auc, bt_move_auc=bt_move_auc, cost_hurdle_bps=cost_hurdle),
            "7d": _window_metrics(rows_7d, bt_dir_auc=bt_dir_auc, bt_move_auc=bt_move_auc, cost_hurdle_bps=cost_hurdle),
            "all": _window_metrics(matched_rows, bt_dir_auc=bt_dir_auc, bt_move_auc=bt_move_auc, cost_hurdle_bps=cost_hurdle),
        },
        "backtest_reference": {
            "split": "test_2025",
            "direction_auc_moved": bt_dir_auc,
            "moved_vs_flat_auc": bt_move_auc,
            "top5_gross_bps": bt_test.get("top5_gross_bps"),
            "buy_hold_gross_bps": bt_test.get("buy_hold_gross_bps"),
            "cost_hurdle_bps": cost_hurdle,
            "ece": bt_test.get("ece"),
            "calibration_bins": bt_test.get("calibration_bins") or [],
        },
        "total_predictions": sum(1 for p in predictions if p.get("status") == "SCORED"),
        "pending_outcomes": sum(
            1 for p in predictions
            if p.get("status") == "SCORED" and str(p.get("prediction_id")) not in {str(r["prediction_id"]) for r in matched_rows}
        ),
        "settled_outcomes": len(matched_rows),
        "expired_outcomes": sum(1 for o in outcomes if o.get("status") == "EXPIRED_SESSION_BOUNDARY"),
    }


def compute_feature_drift_psi(
    predictions: Sequence[Mapping[str, Any]],
    model: DeployedModel,
    *,
    lookback: int = 200,
    min_samples: int = DEFAULT_PSI_MIN_SAMPLES,
) -> Dict[str, Any]:
    """Compute Population Stability Index (PSI) across the 23 features vs training baseline."""
    scored = [p for p in predictions if p.get("status") == "SCORED" and isinstance(p.get("features"), Mapping)]
    sample = scored[-lookback:] if lookback > 0 else scored
    n = len(sample)

    rows: List[Dict[str, Any]] = []
    red_count = 0
    non_iex_red_count = 0
    amber_count = 0
    green_count = 0

    for idx, fname in enumerate(model.feature_names):
        tr_mean = model.means[idx]
        tr_std = model.stds[idx] if model.stds[idx] > 1e-12 else 1.0
        vals: List[float] = []
        for p in sample:
            raw = p["features"].get(fname)
            if raw is None:
                continue
            try:
                f = float(raw)
                if math.isfinite(f):
                    vals.append(f)
            except (TypeError, ValueError):
                continue

        live_count = len(vals)
        is_iex_mismatch = fname in IEX_VS_SIP_FEATURES
        if live_count < max(1, int(min_samples)):
            rows.append({
                "feature": fname,
                "psi": None,
                "status": "insufficient_data",
                "sample_count": live_count,
                "train_mean": round(tr_mean, 6),
                "train_std": round(tr_std, 6),
                "live_mean": round(sum(vals) / live_count, 6) if live_count else None,
                "iex_vs_sip_mismatch": is_iex_mismatch,
            })
            continue

        if fname in SPARSE_EVENT_FEATURES:
            # Sparse SMC event flags cluster near 0 (~90% inactive); use 2-bin inactive vs active PSI.
            zero_cnt = sum(1 for v in vals if abs(v) <= 1e-9)
            act_pairs = [
                (max(zero_cnt / live_count, 1e-4), 0.90),
                (max((live_count - zero_cnt) / live_count, 1e-4), 0.10),
            ]
            psi = sum((ap - ep) * math.log(ap / ep) for ap, ep in act_pairs)
        else:
            counts = [0] * 10
            for v in vals:
                z = (v - tr_mean) / tr_std
                b = bisect.bisect_right(Z_DECILE_EDGES, z)
                counts[b] += 1

            psi = 0.0
            exp_p = 0.10
            for c in counts:
                act_p = max(c / live_count, 1e-4)
                psi += (act_p - exp_p) * math.log(act_p / exp_p)

        if psi >= 0.25:
            status = "red"
            red_count += 1
            if not is_iex_mismatch:
                non_iex_red_count += 1
        elif psi >= 0.10:
            status = "amber"
            amber_count += 1
        else:
            status = "green"
            green_count += 1

        live_mean = sum(vals) / live_count
        live_var = sum((v - live_mean) ** 2 for v in vals) / live_count
        rows.append({
            "feature": fname,
            "psi": round(psi, 4),
            "status": status,
            "sample_count": live_count,
            "train_mean": round(tr_mean, 6),
            "train_std": round(tr_std, 6),
            "live_mean": round(live_mean, 6),
            "live_std": round(math.sqrt(live_var), 6),
            "iex_vs_sip_mismatch": is_iex_mismatch,
        })

    return {
        "sample_size": n,
        "min_samples_required": int(min_samples),
        "summary": {
            "red": red_count,
            "non_iex_red": non_iex_red_count,
            "amber": amber_count,
            "green": green_count,
        },
        "iex_warning": (
            "Live Alpaca bars use the free IEX feed (~2-4% market share), whereas the model was trained on consolidated SIP. "
            "Elevated drift on rel_volume_20 and vol_delta_ratio is an expected feed mismatch, not necessarily broken features."
        ),
        "features": rows,
    }
