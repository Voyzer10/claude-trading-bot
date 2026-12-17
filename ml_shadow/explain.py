"""Why did the model take a trade? Exact per-feature contributions for both ML paper bots (display only).

* Linear bot (SoftmaxLinearModel): the long/short choice is UP vs DOWN, so a feature's push towards UP is
  ``(w_UP - w_DOWN) * z``; the contributions plus the bias difference add up exactly to ``logit_UP - logit_DOWN``.
* Event h60 (HistGradientBoostingRegressor exported as JSON trees): path attribution (Saabas). Each split on the
  path moves the prediction from the parent's value to the child's value and that move is credited to the split
  feature. sklearn stores internal node values unshrunk and leaf values already multiplied by the learning rate, so
  internal values are scaled by it. The contributions plus the bias add up exactly to the prediction.

Nothing here changes a prediction or a trading decision.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

HGB_LEARNING_RATE = 0.05     # us_intraday_v1_2.make_model (event_h60_v1 was frozen with it)

LABELS: Dict[str, str] = {
    # linear bot, 23 core 5m features
    "ret_1": "Return, last 5 min", "ret_3": "Return, last 15 min", "ret_6": "Return, last 30 min",
    "ret_12": "Return, last 60 min", "hl_range_pct": "Bar range (high-low)", "body_ratio": "Candle body / range",
    "upper_wick_ratio": "Upper wick", "lower_wick_ratio": "Lower wick", "close_pos_in_bar": "Close position in bar",
    "rel_volume_20": "Volume vs 20-bar average", "vol_delta_ratio": "Buy/sell volume delta", "vwap_dev": "Distance from VWAP",
    "atr_14_pct": "ATR(14) %", "realized_vol_12": "Realized volatility (1h)", "bb_zscore_20": "Bollinger z-score",
    "bb_bandwidth_20": "Bollinger bandwidth", "ema_9_21_spread": "EMA 9 vs 21", "ema_21_50_spread": "EMA 21 vs 50",
    "rsi_14": "RSI(14)", "macd_hist": "MACD histogram", "smc_bos_choch": "SMC: BOS / CHoCH",
    "smc_liq_sweep": "SMC: liquidity sweep", "smc_fvg": "SMC: fair value gap",
    # event h60
    "tod_min": "Time of day", "gap": "Opening gap", "ret_open": "Return since open", "ret_5m": "Return, last 5 min",
    "ret_30m": "Return, last 30 min", "ret_60m": "Return, last 60 min", "dist_vwap": "Distance from VWAP",
    "dist_hi": "Distance from day high", "dist_lo": "Distance from day low", "or_pos": "Position in opening range",
    "or_width": "Opening range width", "rel_vol": "Volume vs 20-day average", "range_so_far": "Day range so far",
    "last_bar_vol_ratio": "Last bar volume ratio", "d_vol20": "20-day volatility", "d_mom20": "20-day momentum",
    "ret_open_z": "Return since open / daily vol", "spread_est": "Estimated spread",
    "close_vs_bar_vwap": "Close vs bar VWAP", "trade_count_ratio": "Trade count ratio",
    "ret_since_prev_close": "Return since previous close", "prev_last_hour": "Previous day's last hour",
    "mkt_ret_open": "Market return since open", "mkt_ret_30m": "Market return, 30 min",
    "cs_dispersion": "Cross-stock dispersion", "rel_ret_open": "Return vs market since open",
    "abs_gap": "Gap size", "relvol_x_median": "Volume vs other stocks", "n_events_today": "Event stocks today",
}


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def linear_direction(model: Any, z_scores: Mapping[str, Any],
                     features: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """UP-vs-DOWN contributions of a DeployedModel for one scored bar (class order UP, DOWN, NEUTRAL)."""
    names = list(model.feature_names)
    up, dn = model.weights[0], model.weights[1]
    items, total = [], 0.0
    for j, n in enumerate(names):
        z = _num(z_scores.get(n))
        if z is None:
            continue
        c = (up[j] - dn[j]) * z
        total += c
        items.append({"feature": n, "label": LABELS.get(n, n), "value": _num((features or {}).get(n)), "z": round(z, 3),
                      "contribution": round(c, 5)})
    bias = model.biases[0] - model.biases[1]
    items.sort(key=lambda r: -abs(r["contribution"]))
    return {"kind": "linear", "target": "logit(UP) - logit(DOWN)", "bias": round(bias, 5),
            "total": round(total + bias, 5), "items": items}


def tree_contributions(trees: Sequence[Mapping[str, Any]], features: Sequence[str], baseline: float,
                       row: Mapping[str, Any], lr: float = HGB_LEARNING_RATE) -> Tuple[float, Dict[str, float]]:
    """(bias, {feature: contribution}) with bias + sum(contributions) == the TreeEnsemble prediction."""
    x = [_num(row.get(f)) for f in features]
    contrib: Dict[str, float] = {}
    bias = float(baseline)
    for t in trees:
        leaf, fi, thr, ml, lf, rt, val = (t["leaf"], t["feature"], t["threshold"], t["missing_left"], t["left"],
                                          t["right"], t["value"])
        i = 0
        bias += val[0] * lr if not leaf[0] else val[0]
        prev = val[0] * lr
        while not leaf[i]:
            v = x[fi[i]]
            nxt = (lf[i] if ml[i] else rt[i]) if v is None else (lf[i] if v <= thr[i] else rt[i])
            cur = val[nxt] if leaf[nxt] else val[nxt] * lr
            name = features[fi[i]]
            contrib[name] = contrib.get(name, 0.0) + (cur - prev)
            prev, i = cur, nxt
    return bias, contrib


def tree_direction(model_doc: Mapping[str, Any], row: Mapping[str, Any], top: Optional[int] = None) -> Dict[str, Any]:
    m = model_doc
    bias, c = tree_contributions(m["trees"], m["features"], m["baseline"], row)
    items = [{"feature": f, "label": LABELS.get(f, f), "value": _num(row.get(f)), "contribution": round(v * 1e4, 3)}
             for f, v in c.items()]
    items.sort(key=lambda r: -abs(r["contribution"]))
    total = bias + sum(c.values())
    return {"kind": "trees", "target": "predicted 60-min return (bps)", "bias": round(bias * 1e4, 3),
            "total": round(total * 1e4, 3), "items": items[:top] if top else items}
