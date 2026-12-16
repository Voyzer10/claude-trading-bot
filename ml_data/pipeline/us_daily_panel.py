"""Build the daily US-equity training panel from the bulk store (raw + split/dividend-adjusted) with a QA report.

    python -m ml_data.pipeline.us_daily_panel --root E:\\trading-bot\\us_equity_store

Reads the latest complete ``1d`` raw plan and ``1d`` adjusted (``all``) plan written by ``bulk_us_cli`` (chunk ids are
identical in both, so each chunk pair holds the same symbols), and writes, under ``<root>/derived/``:

* ``us_daily_panel_v1.parquet``: one row per symbol and session with raw OHLCV (as traded), ``adj_close``,
  ``adj_factor`` (= adj/raw), ``ret_1d`` and its source, the corporate-action ``event`` seen that day, and universe
  metadata (status, exchange, ETF hint, instrument hint);
* ``us_daily_panel_v1.qa.json``: coverage, empty symbols, adjustment problems, corporate-action steps, extreme returns.

Return rule (``ret_1d`` = close-to-close total return):
* no adjustment step that day (factor unchanged within 0.5%): the exact raw return (no rounding noise from
  adjusted prices);
* a step (dividend / split): the adjusted return ``adj_t / adj_{t-1} - 1``;
* a symbol whose adjusted series is unusable (factor <= 0 anywhere, or adjusted rows missing) falls back to raw returns,
  with any day whose raw move matches a split ratio set to NaN (``raw_split_guard``). These symbols are listed in QA.

Caveats written into the QA report: Alpaca adjusts with every corporate action known today, so adjusted price *levels*
carry post-2025 dividends/splits; use returns (or raw levels) as features, never adjusted levels.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from .bulk_us_cli import ADJUSTMENT, NY, StoreLayout, validate_destination_root

PANEL_VERSION = "us-daily-panel-1.1.0"
MAX_GAP_SESSIONS = 5          # a longer hole starts a new segment: no return across it (halts, delist/relist, ticker reuse)
TRADABLE_MIN_PRICE = 5.0
TRADABLE_MIN_DOLLAR_VOL = 1_000_000.0
TRADABLE_MIN_HISTORY = 252
_SESSION_INDEX: Dict[date, int] = {}


def session_index() -> Dict[date, int]:
    """Verified NYSE sessions 2015..2025 -> consecutive integers (gap = index difference)."""
    if not _SESSION_INDEX:
        from datetime import timedelta
        from ..calendars.verified_schedules import build_verified_us_equity_calendar
        cal = build_verified_us_equity_calendar(calendar_id="XNYS")
        d, i = date(2015, 1, 1), 0
        while d <= date(2025, 12, 31):
            if cal.is_trading_day(d, require_verified=True):
                _SESSION_INDEX[d] = i
                i += 1
            d += timedelta(days=1)
    return _SESSION_INDEX
NO_STEP_TOL = 0.005
SPLIT_RATIOS = sorted({k for k in (2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 100)} |
                      {1 / k for k in (2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 100)} | {1.5, 2 / 3, 1.25, 0.8})
SPLIT_MATCH_TOL = 0.03


def instrument_hint(symbol: str) -> str:
    s = symbol.upper()
    if ".PR" in s:
        return "preferred"
    if s.endswith(".WS") or (len(s) == 5 and "." not in s and s.endswith("W")):
        return "warrant"
    if s.endswith(".U") or (len(s) == 5 and "." not in s and s.endswith("U")):
        return "unit"
    if s.endswith(".RT") or (len(s) == 5 and "." not in s and s.endswith("R")):
        return "right"
    if s.endswith(".WI"):
        return "when_issued"
    return "common_or_fund"


def _near_split(x: float) -> Optional[float]:
    if not (x > 0) or not math.isfinite(x):
        return None
    for r in SPLIT_RATIOS:
        if abs(x / r - 1) <= SPLIT_MATCH_TOL:
            return r
    return None


def _latest_plan(layout: StoreLayout) -> Optional[Dict[str, Any]]:
    plans = sorted((layout.root / "plans").glob("1d_*.json"), key=lambda p: p.stat().st_mtime) \
        if (layout.root / "plans").exists() else []
    return json.loads(plans[-1].read_text(encoding="utf-8")) if plans else None


def _chunk_parquet(layout: StoreLayout, chunk_id: str) -> Optional[Path]:
    mp = layout.root / "manifests" / "1d" / f"{chunk_id}.json"
    if not mp.exists():
        return None
    m = json.loads(mp.read_text(encoding="utf-8"))
    p = layout.root / m["files"]["parquet"]["path"]
    return p if p.is_file() else None


def _read_universe(root: Path) -> Dict[str, Dict[str, str]]:
    ud = root / "universe"
    csvs = sorted(ud.glob("universe_*.csv"), key=lambda p: p.stat().st_mtime) if ud.exists() else []
    meta: Dict[str, Dict[str, str]] = {}
    if csvs:
        with open(csvs[-1], newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                prev = meta.get(row["symbol"])
                if prev is None or row.get("status") == "active":      # prefer the active asset for a reused ticker
                    meta[row["symbol"]] = row
    return meta


def process_chunk(raw_df, adj_df, sessions: Optional[Dict[date, int]] = None) -> Tuple[Any, Dict[str, Any]]:
    """raw_df / adj_df: pandas frames of one chunk. Returns (panel frame, per-chunk QA)."""
    import numpy as np
    import pandas as pd

    qa: Dict[str, Any] = {"adj_bad": [], "steps": Counter(), "other_steps": [], "extreme": [], "split_guarded": 0,
                          "gap_breaks": 0, "multi_segment": []}
    if raw_df.empty:
        return raw_df.iloc[0:0], qa
    a = adj_df[["symbol", "ts_utc", "close"]].rename(columns={"close": "adj_close"})
    df = raw_df.merge(a, on=["symbol", "ts_utc"], how="left").sort_values(["symbol", "ts_utc"]).reset_index(drop=True)
    df["date"] = df["ts_utc"].dt.tz_convert(NY).dt.date
    df["adj_factor"] = df["adj_close"] / df["close"]
    g = df.groupby("symbol", sort=False)
    prev_close = g["close"].shift()
    prev_adj = g["adj_close"].shift()
    prev_f = g["adj_factor"].shift()
    raw_ret = df["close"] / prev_close - 1
    adj_ret = df["adj_close"] / prev_adj - 1
    fstep = df["adj_factor"] / prev_f

    bad = g["adj_factor"].transform(lambda s: bool(s.isna().any() or (s <= 0).any()))
    for sym in sorted(df.loc[bad, "symbol"].unique()):
        sd = df[df.symbol == sym]
        qa["adj_bad"].append({"symbol": sym, "rows": int(len(sd)), "adj_rows": int(sd["adj_close"].notna().sum()),
                              "min_factor": None if sd["adj_factor"].isna().all() else float(sd["adj_factor"].min())})

    sess = sessions if sessions is not None else session_index()
    df["sess_idx"] = df["date"].map(sess)
    gap = df["sess_idx"] - g["sess_idx"].shift()
    df["gap_sessions"] = gap
    brk = gap.isna() | (gap > MAX_GAP_SESSIONS)
    df["segment"] = brk.astype(int).groupby(df["symbol"], sort=False).cumsum()
    gap_break = prev_close.notna() & (gap > MAX_GAP_SESSIONS)
    qa["gap_breaks"] = int(gap_break.sum())
    seg_n = df.groupby("symbol", sort=False)["segment"].max()
    qa["multi_segment"] = [{"symbol": k, "segments": int(v)} for k, v in seg_n[seg_n > 1].items()]
    has_prev = prev_close.notna() & ~gap_break
    step = has_prev & ~bad & ((fstep - 1).abs() > NO_STEP_TOL)
    event = pd.Series("", index=df.index, dtype=object)
    for i in df.index[step]:
        fs = float(fstep[i])
        sr = _near_split(fs)
        if 1.0 < fs <= 1.25 and sr is None:
            event[i] = "dividend"
        elif sr is not None and sr != 1.25 and sr != 0.8:
            event[i] = "split"
        elif 1.0 < fs <= 1.25:
            event[i] = "dividend"
        else:
            event[i] = "other"
            if len(qa["other_steps"]) < 50:
                qa["other_steps"].append({"symbol": df.at[i, "symbol"], "date": str(df.at[i, "date"]),
                                          "factor_step": round(fs, 6)})
    qa["steps"].update(event[event != ""].tolist())

    ret = pd.Series(np.nan, index=df.index)
    src = pd.Series(None, index=df.index, dtype=object)
    ok = has_prev & ~bad
    nostep = ok & ~step
    ret[nostep], src[nostep] = raw_ret[nostep], "raw"
    ret[ok & step], src[ok & step] = adj_ret[ok & step], "adj"
    fb = has_prev & bad
    ret[fb], src[fb] = raw_ret[fb], "raw_fallback"
    guard = fb & raw_ret.notna() & ((1 + raw_ret).map(_near_split).notna()) & (raw_ret.abs() > 0.3)
    ret[guard], src[guard] = np.nan, "raw_split_guard"
    qa["split_guarded"] = int(guard.sum())
    src[gap_break] = "gap"
    df["ret_1d"], df["ret_source"], df["event"] = ret, src, event

    ext = df[df["ret_1d"].abs() > 0.5]
    qa["extreme"] = [{"symbol": r.symbol, "date": str(r.date), "ret_1d": round(float(r.ret_1d), 4), "src": r.ret_source}
                     for r in ext.itertuples()][:200]
    qa["extreme_n"] = int(len(ext))
    return df, qa


def add_tradable_flag(df) -> None:
    """Point-in-time liquidity/price/history filter using only information up to the previous session."""
    key = [df["symbol"], df["segment"]]
    dv = (df["close"] * df["volume"]).astype(float)
    df["dollar_vol_20d_prev"] = dv.groupby(key).transform(lambda s: s.rolling(20, min_periods=20).median().shift())
    df["history_prev"] = df.groupby(key).cumcount()
    prev_close = df.groupby(key)["close"].shift()
    df["tradable_v1"] = ((df["instrument_hint"] == "common_or_fund") & ~df["etf_hint"]
                         & (prev_close >= TRADABLE_MIN_PRICE)
                         & (df["dollar_vol_20d_prev"] >= TRADABLE_MIN_DOLLAR_VOL)
                         & (df["history_prev"] >= TRADABLE_MIN_HISTORY)).fillna(False)


def build_panel(root: Path, *, out: TextIO, limit_chunks: Optional[int] = None) -> Dict[str, Any]:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    raw_l, adj_l = StoreLayout(root, ADJUSTMENT), StoreLayout(root, "all")
    raw_plan, adj_plan = _latest_plan(raw_l), _latest_plan(adj_l)
    if raw_plan is None or adj_plan is None:
        raise SystemExit("need both a raw and an adjusted ('all') 1d download first")
    adj_ids = {c["chunk_id"] for c in adj_plan["chunks"]}
    planned_syms = {s for c in raw_plan["chunks"] for s in c["symbols"]}
    universe = _read_universe(root)
    out_dir = root / "derived"
    out_dir.mkdir(parents=True, exist_ok=True)
    panel_path = out_dir / "us_daily_panel_v1.parquet"
    tmp_path = panel_path.with_name(panel_path.name + ".tmp")
    writer = None
    agg: Dict[str, Any] = {"adj_bad": [], "steps": Counter(), "other_steps": [], "extreme": [], "extreme_n": 0,
                           "split_guarded": 0, "missing_chunks": [], "rows": 0, "gap_breaks": 0, "multi_segment": [],
                           "tradable_rows": 0, "tradable_extreme_n": 0, "tradable_extreme": []}
    tradable_year_syms: Dict[int, set] = defaultdict(set)
    syms_with_rows: set = set()
    year_syms: Dict[int, set] = defaultdict(set)
    first_last: Dict[str, Tuple[date, date, int]] = {}
    chunks = raw_plan["chunks"][: limit_chunks or None]
    sessions = session_index()
    for n, c in enumerate(chunks, 1):
        rp = _chunk_parquet(raw_l, c["chunk_id"])
        ap = _chunk_parquet(adj_l, c["chunk_id"]) if c["chunk_id"] in adj_ids else None
        if rp is None:
            agg["missing_chunks"].append(c["chunk_id"])
            continue
        raw_df = pd.read_parquet(rp)
        adj_df = pd.read_parquet(ap) if ap is not None else raw_df.iloc[0:0]
        df, qa = process_chunk(raw_df, adj_df, sessions)
        if ap is None:
            agg["missing_chunks"].append(c["chunk_id"] + " (adjusted)")
        for k in ("adj_bad", "other_steps", "extreme"):
            agg[k].extend(qa[k])
        agg["steps"].update(qa["steps"])
        agg["extreme_n"] += qa.get("extreme_n", 0)
        agg["split_guarded"] += qa["split_guarded"]
        agg["gap_breaks"] += qa["gap_breaks"]
        agg["multi_segment"].extend(qa["multi_segment"])
        if df.empty:
            continue
        for sym, sd in df.groupby("symbol"):
            syms_with_rows.add(sym)
            first_last[sym] = (sd["date"].iloc[0], sd["date"].iloc[-1], len(sd))
        for y, sd in df.groupby(df["ts_utc"].dt.tz_convert(NY).dt.year):
            year_syms[int(y)].update(sd["symbol"].unique())
        u = df["symbol"].map(lambda s: universe.get(s, {}))
        df["status"] = u.map(lambda m: m.get("status", ""))
        df["exchange"] = u.map(lambda m: m.get("exchange", ""))
        df["etf_hint"] = u.map(lambda m: str(m.get("etf_hint", "")).lower() == "true")
        df["symbol_dup"] = u.map(lambda m: str(m.get("symbol_dup", "")).lower() == "true")
        df["instrument_hint"] = df["symbol"].map(instrument_hint)
        add_tradable_flag(df)
        tr = df[df["tradable_v1"]]
        agg["tradable_rows"] += len(tr)
        for y, sd in tr.groupby(tr["ts_utc"].dt.tz_convert(NY).dt.year):
            tradable_year_syms[int(y)].update(sd["symbol"].unique())
        te = tr[tr["ret_1d"].abs() > 0.5]
        agg["tradable_extreme_n"] += len(te)
        agg["tradable_extreme"].extend({"symbol": r.symbol, "date": str(r.date), "ret_1d": round(float(r.ret_1d), 4),
                                        "src": r.ret_source, "event": r.event} for r in te.itertuples())
        cols = ["symbol", "date", "segment", "gap_sessions", "open", "high", "low", "close", "volume", "trade_count",
                "vwap", "adj_close", "adj_factor", "ret_1d", "ret_source", "event", "status", "exchange", "etf_hint",
                "symbol_dup", "instrument_hint", "dollar_vol_20d_prev", "history_prev", "tradable_v1"]
        table = pa.Table.from_pandas(df[cols], preserve_index=False)
        if writer is None:
            writer = pq.ParquetWriter(tmp_path, table.schema, compression="zstd")
        writer.write_table(table.cast(writer.schema))
        agg["rows"] += len(df)
        if n % 50 == 0 or n == len(chunks):
            out.write(f"[panel] {n}/{len(chunks)} chunks | {agg['rows']:,} rows\n")
            out.flush()
    if writer is not None:
        writer.close()
        tmp_path.replace(panel_path)

    empty = sorted(planned_syms - syms_with_rows)
    by_status = Counter(universe.get(s, {}).get("status", "unknown") for s in empty)
    by_hint = Counter(instrument_hint(s) for s in empty)
    inst = Counter(instrument_hint(s) for s in syms_with_rows)
    short = sum(1 for v in first_last.values() if v[2] < 252)
    qa_doc = {
        "version": PANEL_VERSION, "panel": panel_path.name if writer is not None else None,
        "raw_plan_sha256": raw_plan["plan_sha256"], "adj_plan_sha256": adj_plan["plan_sha256"],
        "rows": agg["rows"], "symbols_planned": len(planned_syms), "symbols_with_rows": len(syms_with_rows),
        "symbols_by_instrument_hint": dict(inst), "symbols_under_1y_of_history": short,
        "symbols_per_year": {y: len(s) for y, s in sorted(year_syms.items())},
        "empty_symbols": {"n": len(empty), "by_status": dict(by_status), "by_instrument_hint": dict(by_hint),
                          "inactive_examples": [s for s in empty if universe.get(s, {}).get("status") == "inactive"][:50]},
        "adjustment": {"unusable_symbols": agg["adj_bad"], "steps": dict(agg["steps"]),
                       "other_steps_sample": agg["other_steps"][:50], "raw_split_guarded_days": agg["split_guarded"]},
        "extreme_returns": {"abs_gt_50pct": agg["extreme_n"], "sample": agg["extreme"][:100]},
        "missing_chunks": agg["missing_chunks"],
        "gaps": {"breaks_gt_%d_sessions" % MAX_GAP_SESSIONS: agg["gap_breaks"],
                 "symbols_with_multiple_segments": len(agg["multi_segment"]),
                 "multi_segment_sample": agg["multi_segment"][:100]},
        "tradable_v1": {
            "rule": f"common_or_fund, not etf_hint, prev close >= {TRADABLE_MIN_PRICE}, 20d median dollar volume (prior days) "
                    f">= {TRADABLE_MIN_DOLLAR_VOL:,.0f}, >= {TRADABLE_MIN_HISTORY} prior sessions in the segment",
            "rows": agg["tradable_rows"],
            "symbols_per_year": {y: len(v) for y, v in sorted(tradable_year_syms.items())},
            "extreme_abs_gt_50pct": agg["tradable_extreme_n"],
            "extreme_sample": sorted(agg["tradable_extreme"], key=lambda e: -abs(e["ret_1d"]))[:100]},
        "caveats": [
            "Survivorship: Alpaca's inactive asset list covers only part of the names delisted since 2016, so early years "
            "under-represent companies that later died; compare symbols_per_year against exchange listing counts.",
            "A gap of more than %d sessions starts a new segment with no return across it (halts, relistings, reused "
            "tickers such as AA before/after the Nov-2016 Alcoa split)." % MAX_GAP_SESSIONS,
            "Adjusted ('all') prices include every corporate action Alpaca knows today, incl. post-2025 ones: use returns "
            "or raw levels as features, never adjusted price levels.",
            "Symbols in adjustment.unusable_symbols use raw returns with split-like days set to NaN.",
            "status / exchange come from today's /v2/assets snapshot, not point-in-time listing history.",
            "instrument_hint and etf_hint are symbol/name heuristics, not authoritative security types.",
        ],
    }
    (out_dir / "us_daily_panel_v1.qa.json").write_text(json.dumps(qa_doc, indent=2, default=str) + "\n", encoding="utf-8")
    return qa_doc


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.pipeline.us_daily_panel", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--limit-chunks", type=int, default=None, help="only the first N chunks (quick check)")
    args = ap.parse_args(argv)
    root = validate_destination_root(Path(args.root))
    qa = build_panel(root, out=out, limit_chunks=args.limit_chunks)
    summary = {k: qa[k] for k in ("rows", "symbols_planned", "symbols_with_rows", "symbols_under_1y_of_history")}
    summary["empty_symbols"] = {k: qa["empty_symbols"][k] for k in ("n", "by_status", "by_instrument_hint")}
    summary["adjustment_unusable"] = [d["symbol"] for d in qa["adjustment"]["unusable_symbols"]]
    summary["adjustment_steps"] = qa["adjustment"]["steps"]
    summary["raw_split_guarded_days"] = qa["adjustment"]["raw_split_guarded_days"]
    summary["extreme_returns_abs_gt_50pct"] = qa["extreme_returns"]["abs_gt_50pct"]
    summary["symbols_per_year"] = qa["symbols_per_year"]
    summary["gap_breaks"] = qa["gaps"]["breaks_gt_%d_sessions" % MAX_GAP_SESSIONS]
    summary["symbols_with_multiple_segments"] = qa["gaps"]["symbols_with_multiple_segments"]
    summary["tradable_v1"] = {k: qa["tradable_v1"][k] for k in ("rows", "symbols_per_year", "extreme_abs_gt_50pct")}
    summary["missing_chunks"] = len(qa["missing_chunks"])
    out.write("PANEL QA " + json.dumps(summary, indent=2, default=str) + "\n")
    out.write(f"Full report: {root / 'derived' / 'us_daily_panel_v1.qa.json'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
