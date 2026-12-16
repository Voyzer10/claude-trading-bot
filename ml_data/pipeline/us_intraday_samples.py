"""Intraday v1, stage 1: turn stored 5m bars into decision samples (features + forward labels), one file per quarter.

    python -m ml_data.pipeline.us_intraday_samples --root E:\\trading-bot\\us_equity_store [--horizon-min 60]

Decision points: every 30 minutes from 10:00 to 15:00 ET (regular session only; early-close days stop earlier).
At a decision time T the model may use only bars that have *closed* by T (bar start + 5m <= T). The trade enters at
the open of the bar starting at T and exits at the close of the bar ending at T + horizon, or at the last bar of the
session if that comes first. Nothing is held overnight.

Daily context comes from the daily panel and is known before the open of day D: previous close on day D's price basis
(split/dividend factor), 20-day average share volume, 20-day daily volatility and momentum, and the previous day's
out-of-sample daily-rank score when a ``us_daily_rank_v1`` run exists (2019+ only, NaN otherwise).

v1.2 adds ``fwd_close`` (entry at T's bar open, exit at the session's last bar close).
v1.1 adds a per-stock cost estimate (Abdi-Ranaldo spread from the previous days' 5m high/low/close), last-bar
order-flow proxies and the previous day's last-hour move.

Output: ``<root>/derived/intraday_samples_v1_1/<YYYY-MM-DD>.parquet`` per quarter (resumable: existing files of this
version are skipped) and ``_manifest.json``.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

from .bulk_us_cli import NY, StoreLayout, validate_destination_root

SAMPLES_VERSION = "us-intraday-samples-1.2.0"
SAMPLES_DIR = "intraday_samples_v1_1"
SPREAD_CAP = 0.005                                  # 50 bps: anything wider is noise from the estimator
BAR_MIN = 5
DECISIONS_MIN = tuple(range(30, 331, 30))          # minutes after 09:30 -> 10:00 .. 15:00
FEATURES_SYMBOL = [
    "tod_min", "gap", "ret_open", "ret_5m", "ret_30m", "ret_60m", "dist_vwap", "dist_hi", "dist_lo",
    "or_pos", "or_width", "rel_vol", "range_so_far", "last_bar_vol_ratio",
    "d_vol20", "d_mom20", "d_rank_prev", "ret_open_z",
]
FEATURES_SYMBOL_V11 = FEATURES_SYMBOL + [
    "spread_est", "close_vs_bar_vwap", "trade_count_ratio", "ret_since_prev_close", "prev_last_hour",
]


def day_stats(x, gid_symbol, gid_day):
    """Per (symbol, day) from the full grid: Abdi-Ranaldo spread and the last-hour return (12 bars)."""
    import pandas as pd
    lc = np.log(x["close"])
    eta = (np.log(x["high"]) + np.log(x["low"])) / 2
    eta_next = eta.groupby(x["gid"]).shift(-1)
    prod = (lc - eta) * (lc - eta_next)
    s2 = 4 * prod.groupby(x["gid"]).mean()
    spread = np.sqrt(s2.clip(lower=0)).clip(upper=SPREAD_CAP)
    c = x["c"]
    last = c.groupby(x["gid"]).last()
    before = c.groupby(x["gid"]).nth(-13)
    before.index = x.loc[before.index, "gid"].to_numpy() if len(before) else before.index
    lh = last / before.reindex(last.index) - 1
    return pd.DataFrame({"symbol": gid_symbol, "day": gid_day, "spread_day": spread.reindex(range(len(gid_symbol))).to_numpy(),
                         "last_hour": lh.reindex(range(len(gid_symbol))).to_numpy()})
_SESSION_CACHE: Dict[date, Optional[int]] = {}


def session_minutes(d: date) -> Optional[int]:
    """Regular-session length in minutes from the verified calendar (390, or 210 on early closes); None if closed."""
    if d not in _SESSION_CACHE:
        from ..calendars.verified_schedules import build_verified_us_equity_calendar
        cal = getattr(session_minutes, "_cal", None)
        if cal is None:
            cal = build_verified_us_equity_calendar(calendar_id="XNYS")
            session_minutes._cal = cal  # type: ignore[attr-defined]
        if not cal.is_trading_day(d, require_verified=True):
            _SESSION_CACHE[d] = None
        else:
            o, c = cal.session_bounds(d, require_verified=True)
            _SESSION_CACHE[d] = int((c - o).total_seconds() // 60)
    return _SESSION_CACHE[d]


# ----------------------------------------------------------------------------------------------------- daily context

def daily_context(panel) -> Dict[Tuple[str, date], Dict[str, float]]:
    """Per (symbol, day D): values known before D's open."""
    import pandas as pd
    p = panel.sort_values(["symbol", "date"]).reset_index(drop=True)
    f = p["adj_factor"].where(p["adj_factor"] > 0).fillna(1.0)
    g = p.groupby("symbol", sort=False)
    prev_close = g["close"].shift()
    prev_f = f.groupby(p["symbol"]).shift()
    p["prev_close_adj"] = prev_close * prev_f / f
    vol = p["volume"].astype(float)
    p["adv20"] = vol.groupby(p["symbol"]).transform(lambda s: s.shift().rolling(20, min_periods=10).mean())
    lr = np.log1p(p["ret_1d"].clip(lower=-0.99))
    p["d_vol20"] = lr.groupby(p["symbol"]).transform(lambda s: s.shift().rolling(20, min_periods=10).std())
    p["d_mom20"] = lr.groupby(p["symbol"]).transform(lambda s: s.shift().rolling(20, min_periods=10).sum())
    if "d_rank" in p.columns:
        p["d_rank_prev"] = g["d_rank"].shift()
    else:
        p["d_rank_prev"] = np.nan
    cols = ["prev_close_adj", "adv20", "d_vol20", "d_mom20", "d_rank_prev"]
    return {(s, d): dict(zip(cols, vals)) for s, d, *vals in
            p[["symbol", "date"] + cols].itertuples(index=False, name=None)}


# ------------------------------------------------------------------------------------------------------ per chunk

def samples_from_bars(bars, ctx: Dict[Tuple[str, date], Dict[str, float]], *, horizon_min: int = 60,
                      decisions: Sequence[int] = DECISIONS_MIN):
    """bars: 5m bars of one chunk (any symbols, any days). Returns a frame of decision samples (vectorised)."""
    import pandas as pd
    b = bars[bars["session"] == "regular"]
    if b.empty:
        return pd.DataFrame()
    ny = b["ts_utc"].dt.tz_convert(NY)
    b = b.assign(day=ny.dt.date, tod=((ny - ny.dt.normalize()).dt.total_seconds() // 60).astype(int) - 570)
    pairs = b[["symbol", "day"]].drop_duplicates().reset_index(drop=True)
    pairs["smin"] = pairs["day"].map(session_minutes)
    pairs = pairs[pairs["smin"].notna()].reset_index(drop=True)
    if pairs.empty:
        return pd.DataFrame()
    nb = (pairs["smin"] // BAR_MIN).astype(int).to_numpy()
    gid = np.repeat(np.arange(len(pairs)), nb)
    tod = np.concatenate([np.arange(0, k * BAR_MIN, BAR_MIN) for k in nb])
    grid = pd.DataFrame({"gid": gid, "tod": tod, "symbol": pairs["symbol"].to_numpy()[gid],
                         "day": pairs["day"].to_numpy()[gid], "nbars": nb[gid]})
    x = grid.merge(b[["symbol", "day", "tod", "open", "high", "low", "close", "volume", "vwap", "trade_count"]],
                   on=["symbol", "day", "tod"], how="left").sort_values(["gid", "tod"]).reset_index(drop=True)
    g = x.groupby("gid", sort=False)
    traded = x["volume"].fillna(0) > 0
    x["c"] = g["close"].ffill()
    v = x["volume"].fillna(0).astype(float)
    pv = (x["vwap"].fillna(x["close"]) * x["volume"]).fillna(0)
    cumv = v.groupby(x["gid"]).cumsum()
    vwap = pv.groupby(x["gid"]).cumsum() / cumv.where(cumv > 0)
    hi = x.groupby("gid")["high"].cummax()
    lo = x.groupby("gid")["low"].cummin()
    nseen = traded.astype(int).groupby(x["gid"]).cumsum()
    first_open = x["open"].where(traded).groupby(x["gid"]).transform("first")
    orh = x["high"].where(x["tod"] < 30).groupby(x["gid"]).transform("max")
    orl = x["low"].where(x["tod"] < 30).groupby(x["gid"]).transform("min")
    day_close = x.groupby("gid")["c"].transform("last")
    n_traded = traded.groupby(x["gid"]).transform("sum")
    hb = horizon_min // BAR_MIN

    def sh(s, k):
        return s.groupby(x["gid"]).shift(k)
    entry_open = sh(x["open"], -1)
    entry_traded = sh(traded.astype(float), -1) > 0
    exit_c = sh(x["c"], -hb)                                   # bar ending at T + horizon (entry bar is i+1)
    exit_px = exit_c.where(exit_c.notna(), day_close)
    is_dec = x["tod"].isin([m - BAR_MIN for m in decisions]) & (x["tod"] + BAR_MIN < x["nbars"] * BAR_MIN)
    sel = is_dec & entry_traded & x["c"].notna() & (n_traded >= 10)
    c = x["c"]
    d = pd.DataFrame({"symbol": x["symbol"], "date": x["day"], "tod_min": x["tod"] + BAR_MIN})
    d["ret_open"] = c / first_open - 1
    d["ret_5m"] = c / sh(c, 1) - 1
    d["ret_30m"] = c / sh(c, 6) - 1
    d["ret_60m"] = c / sh(c, 12) - 1
    d["dist_vwap"] = c / vwap - 1
    d["dist_hi"] = c / hi - 1
    d["dist_lo"] = c / lo - 1
    width = orh - orl
    d["or_pos"] = ((c - orl) / width).where(width > 0, 0.5)
    d["or_width"] = width / first_open
    d["range_so_far"] = (hi - lo) / first_open
    d["last_bar_vol_ratio"] = (v / (cumv / nseen.clip(lower=1))).where(cumv > 0)
    d["entry_px"] = entry_open
    d["fwd"] = exit_px / entry_open - 1
    d["fwd_close"] = day_close / entry_open - 1              # hold to the session's last bar
    d["exit_is_close"] = (x["tod"] + BAR_MIN * (hb + 1)) >= x["nbars"] * BAR_MIN
    d["close_vs_bar_vwap"] = x["close"] / x["vwap"] - 1
    tc = x["trade_count"].fillna(0).astype(float)
    d["trade_count_ratio"] = (tc / (tc.groupby(x["gid"]).cumsum() / nseen.clip(lower=1))).where(tc.groupby(x["gid"]).cumsum() > 0)
    d["_gid"] = x["gid"]
    d["_cumv"] = cumv
    d["_open"] = first_open
    # previous-day context inside this chunk (first day of a quarter has none -> NaN)
    ds = day_stats(x, pairs["symbol"].to_numpy(), pairs["day"].to_numpy()).sort_values(["symbol", "day"])
    gsym = ds.groupby("symbol", sort=False)
    ds["spread_est"] = gsym["spread_day"].transform(lambda s_: s_.shift().rolling(5, min_periods=1).mean())
    ds["prev_last_hour"] = gsym["last_hour"].shift()
    ds["prev_close_chunk"] = np.nan
    d = d[sel].reset_index(drop=True)
    if d.empty:
        return d
    d = d.merge(ds[["symbol", "day", "spread_est", "prev_last_hour"]].rename(columns={"day": "date"}),
                on=["symbol", "date"], how="left")
    keys = list(zip(d["symbol"], d["date"]))
    kk = [ctx.get(k, {}) for k in keys]
    pc = np.array([k.get("prev_close_adj", np.nan) for k in kk], dtype=float)
    adv = np.array([k.get("adv20", np.nan) for k in kk], dtype=float)
    d["d_vol20"] = np.array([k.get("d_vol20", np.nan) for k in kk], dtype=float)
    d["d_mom20"] = np.array([k.get("d_mom20", np.nan) for k in kk], dtype=float)
    d["d_rank_prev"] = np.array([k.get("d_rank_prev", np.nan) for k in kk], dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        d["gap"] = np.where(pc > 0, d["_open"] / pc - 1, np.nan)
        d["rel_vol"] = np.where(adv > 0, d["_cumv"] / adv, np.nan)
        d["ret_open_z"] = np.where(d["d_vol20"] > 0, d["ret_open"] / d["d_vol20"], np.nan)
        d["ret_since_prev_close"] = np.where(pc > 0, (d["ret_open"] + 1) * d["_open"] / pc - 1, np.nan)
    d = d.drop(columns=["_cumv", "_open", "_gid"])
    for col in FEATURES_SYMBOL_V11:
        d[col] = d[col].astype("float32")
    return d


# ----------------------------------------------------------------------------------------------------------- driver

def _load_panel_with_rank(root: Path, symbols: set):
    import pandas as pd
    panel = pd.read_parquet(root / "derived" / "us_daily_panel_v1.parquet",
                            columns=["symbol", "date", "close", "volume", "adj_factor", "ret_1d"])
    panel = panel[panel["symbol"].isin(symbols)].copy()
    runs = sorted((root / "derived" / "models" / "us_daily_rank_v1").glob("*/oos_predictions.parquet"))
    if runs:
        r = pd.read_parquet(runs[-1], columns=["symbol", "date", "score_model"])
        r = r[r["symbol"].isin(symbols)]
        r["date"] = pd.to_datetime(r["date"]).dt.date
        r["d_rank"] = r.groupby("date")["score_model"].rank(pct=True)
        panel = panel.merge(r[["symbol", "date", "d_rank"]], on=["symbol", "date"], how="left")
    return panel, (runs[-1].parent.name if runs else None)


def build(root: Path, *, horizon_min: int, out: TextIO, limit_windows: Optional[int] = None) -> Dict[str, Any]:
    import pandas as pd
    layout = StoreLayout(root)
    plans = sorted((root / "plans").glob("5m_*.json"), key=lambda p: p.stat().st_mtime)
    if not plans:
        raise SystemExit("no 5m plan found: run bulk_us_cli intraday first")
    plan = json.loads(plans[-1].read_text(encoding="utf-8"))
    by_window: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in plan["chunks"]:
        by_window[re.search(r"_(\d{4}-\d{2}-\d{2})_", c["chunk_id"]).group(1)].append(c)
    symbols = {s for c in plan["chunks"] for s in c["symbols"]}
    panel, rank_run = _load_panel_with_rank(root, symbols)
    ctx = daily_context(panel)
    del panel
    od = root / "derived" / SAMPLES_DIR
    od.mkdir(parents=True, exist_ok=True)
    tag = {"version": SAMPLES_VERSION, "horizon_min": horizon_min, "plan_sha256": plan["plan_sha256"],
           "daily_rank_run": rank_run}
    summary = {"windows": 0, "skipped_existing": 0, "chunks_missing": 0, "samples": 0}
    t0 = time.time()
    windows = sorted(by_window)[: limit_windows or None]
    for wi, w in enumerate(windows, 1):
        outp = od / f"{w}.parquet"
        metap = od / f"{w}.json"
        if outp.exists() and metap.exists() and json.loads(metap.read_text()) == {**tag, "missing": 0}:
            summary["skipped_existing"] += 1
            continue
        frames = []
        missing = 0
        for c in by_window[w]:
            mp = layout.root / "manifests" / "5m" / f"{c['chunk_id']}.json"
            if not mp.exists():
                missing += 1
                continue
            m = json.loads(mp.read_text(encoding="utf-8"))
            bars = pd.read_parquet(layout.root / m["files"]["parquet"]["path"])
            s = samples_from_bars(bars, ctx, horizon_min=horizon_min)
            if len(s):
                frames.append(s)
        if frames:
            df = pd.concat(frames, ignore_index=True)
            tmp = outp.with_name(outp.name + ".tmp")
            df.to_parquet(tmp, compression="zstd")
            tmp.replace(outp)
            metap.write_text(json.dumps({**tag, "missing": missing}), encoding="utf-8")
            summary["samples"] += len(df)
        summary["chunks_missing"] += missing
        summary["windows"] += 1
        out.write(f"[samples] {wi}/{len(windows)} {w}: {sum(len(f) for f in frames):,} samples "
                  f"({time.time() - t0:.0f}s)\n")
        out.flush()
    (od / "_manifest.json").write_text(json.dumps({**tag, **summary}, indent=2), encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.pipeline.us_intraday_samples", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--horizon-min", type=int, default=60, choices=(30, 60, 90, 120))
    ap.add_argument("--limit-windows", type=int, default=None, help="only the first N quarters (quick check)")
    a = ap.parse_args(argv)
    s = build(validate_destination_root(Path(a.root)), horizon_min=a.horizon_min, out=out,
              limit_windows=a.limit_windows)
    out.write("SAMPLES " + json.dumps(s) + "\n")
    if s["chunks_missing"]:
        out.write("Note: some 5m chunks are not downloaded yet; re-run after the download to fill those quarters.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
