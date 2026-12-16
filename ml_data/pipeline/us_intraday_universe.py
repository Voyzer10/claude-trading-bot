"""Pick the intraday (5m) download universe from the daily panel: the most liquid common stocks, year by year.

    python -m ml_data.pipeline.us_intraday_universe --root E:\\trading-bot\\us_equity_store [--top 500]

For every calendar year Y in the panel, rank common stocks (not ETF-hinted, close >= $5) by their median daily dollar
volume in Y and keep the top N. The download universe is the union over all years, so names that were liquid once
and later delisted are included (less survivorship bias than today's index lists).

Point-in-time membership for training is written separately: a stock belongs to the trading universe in year Y only
if it was in the top N of year Y-1 (2016 uses 2016 itself and is flagged ``not_point_in_time``).

Writes ``<root>/universe/intraday_top{N}_v1.txt`` (symbols file for ``bulk_us_cli intraday``) and
``<root>/universe/intraday_top{N}_v1.membership.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, TextIO

from .bulk_us_cli import SYMBOL_RE, validate_destination_root

VERSION = "us-intraday-universe-1.0.0"
MIN_PRICE = 5.0


def select_universe(panel, top: int) -> Dict[str, Any]:
    df = panel[(panel["instrument_hint"] == "common_or_fund") & ~panel["etf_hint"] & (panel["close"] >= MIN_PRICE)]
    df = df.assign(year=df["date"].map(lambda d: d.year), dv=df["close"] * df["volume"])
    med = df.groupby(["year", "symbol"])["dv"].median().reset_index()
    by_year: Dict[int, list] = {}
    for y, g in med.groupby("year"):
        by_year[int(y)] = sorted(g.nlargest(top, "dv")["symbol"].tolist())
    years = sorted(by_year)
    membership = {}
    for y in years:
        src = y - 1 if (y - 1) in by_year else y
        membership[y] = {"symbols": by_year[src], "selected_from_year": src, "not_point_in_time": src == y}
    union = sorted({s for v in by_year.values() for s in v if SYMBOL_RE.fullmatch(s)})
    return {"by_year": by_year, "membership": membership, "union": union}


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    import pandas as pd
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.pipeline.us_intraday_universe", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--top", type=int, default=500)
    a = ap.parse_args(argv)
    if not (50 <= a.top <= 2000):
        raise SystemExit("--top must be 50..2000")
    root = validate_destination_root(Path(a.root))
    panel_path = root / "derived" / "us_daily_panel_v1.parquet"
    if not panel_path.is_file():
        raise SystemExit(f"panel not found: {panel_path}")
    panel = pd.read_parquet(panel_path, columns=["symbol", "date", "close", "volume", "instrument_hint", "etf_hint"])
    res = select_universe(panel, a.top)
    ud = root / "universe"
    ud.mkdir(parents=True, exist_ok=True)
    sym_path = ud / f"intraday_top{a.top}_v1.txt"
    body = "".join(s + "\n" for s in res["union"])
    header = (f"# {VERSION}: union of yearly top-{a.top} common stocks by median daily dollar volume "
              f"(close >= ${MIN_PRICE:g}), years {min(res['by_year'])}-{max(res['by_year'])}\n")
    sym_path.write_text(header + body, encoding="utf-8")
    meta = {"version": VERSION, "top": a.top, "min_price": MIN_PRICE, "symbols_file": sym_path.name,
            "symbols_sha256": hashlib.sha256(body.encode()).hexdigest(), "n_union": len(res["union"]),
            "per_year_counts": {y: len(v) for y, v in res["by_year"].items()},
            "membership": {str(y): v for y, v in res["membership"].items()}}
    (ud / f"intraday_top{a.top}_v1.membership.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    yearly = sorted(res["by_year"])
    churn = {y: len(set(res["by_year"][y]) - set(res["by_year"][y - 1])) for y in yearly[1:]}
    out.write(json.dumps({"symbols_file": str(sym_path), "n_union": len(res["union"]),
                          "new_names_per_year": churn}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
