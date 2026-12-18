"""Download US futures 1-minute bars from Databento (CME Globex) into the local store, cost-first and resumable.

    python -m ml_data.pipeline.futures_databento --root E:\\trading-bot\\us_equity_store              # cost only
    python -m ml_data.pipeline.futures_databento --root ... --download --max-cost 100                # then download
    python -m ml_data.pipeline.futures_databento --root ... --verify                                 # re-hash files

Owner, 17 Dec 2026: futures only (no options), for paper research. Indian residents may not trade foreign futures
under LRS; nothing here can place an order.

* Instruments: the volume-ranked front contract (Databento continuous symbology ``ROOT.v.0``) of ES, NQ, RTY, YM
  (equity index), ZN (10-year note), CL (crude), GC (gold) and 6E (euro). Prices are the traded contract's raw prices;
  the contract changes at each roll, so ``instrument_id`` / ``contract`` are kept and returns must not cross a roll.
* 2016-01-01 .. 2025-12-31 only. **2026+ is never requested** (the holdout).
* The API key comes from the environment variable ``DATABENTO_API_KEY`` or a hidden prompt; it is never printed,
  logged or written anywhere.
* Default mode only asks Databento for the price of the request (``metadata.get_cost``, free). ``--download`` refuses
  to run when the total estimate is above ``--max-cost`` (USD; Databento gives new accounts $125 of free credits).
* Layout under ``<root>/futures/``: ``raw/1m/<ROOT>/<year>.dbn.zst`` (as delivered), ``bars/1m/<ROOT>/<year>.parquet``
  (ts_utc, open, high, low, close, volume, instrument_id, contract) and ``manifests/1m/<ROOT>_<year>.json`` (rows,
  sha256 of both files, request, estimated cost). Market data never goes into git.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

DATASET = "GLBX.MDP3"
SCHEMA = "ohlcv-1m"           # --tf 1d switches to ohlcv-1d (daily bars, for monthly / weekly strategies)
TF = "1m"
STYPE_IN = "continuous"
ROOTS = ("ES", "NQ", "RTY", "YM", "ZN", "CL", "GC", "6E")
# Daily universe (CME Group exchanges only) for the Quantpedia futures strategies (owner, 18 Dec 2026)
ROOTS_1D = ("ES", "NQ", "RTY", "YM", "ZT", "ZF", "ZN", "ZB", "6E", "6J", "6B", "6A", "6C", "6S",
            "CL", "NG", "RB", "HO", "GC", "SI", "HG", "ZC", "ZS", "ZW", "ZL", "ZM", "LE", "HE")
START_YEAR, END_YEAR = 2016, 2025
HOLDOUT_START = date(2026, 1, 1)
VERSION = "futures-databento-1.0.0"


ROLL = "v"            # v = most volume the previous day; c = calendar (nearest expiry); n = open interest


def symbol_for(root: str) -> str:
    return f"{root}.{ROLL}.0"


def year_range(year: int) -> tuple:
    """[start, end) of one calendar year, never reaching into the 2026+ holdout."""
    if year >= HOLDOUT_START.year:
        raise SystemExit(f"{year} is in the 2026+ holdout: refusing")
    return f"{year}-01-01", f"{year + 1}-01-01"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def get_client(key: Optional[str] = None):
    import databento as db                                        # pip install databento
    key = key or os.environ.get("DATABENTO_API_KEY") or getpass.getpass("Databento API key (hidden): ")
    if not key:
        raise SystemExit("no Databento API key")
    return db.Historical(key)


def estimate(client, roots: Sequence[str], years: Sequence[int],
             log: Callable[[str], None] = lambda s: None) -> Dict[str, Dict[int, float]]:
    """Free cost check per root and year. A (root, year) Databento cannot resolve is reported and left out."""
    out: Dict[str, Dict[int, float]] = {}
    for r in roots:
        out[r] = {}
        for y in years:
            s, e = year_range(y)
            try:
                out[r][y] = float(client.metadata.get_cost(dataset=DATASET, symbols=[symbol_for(r)], stype_in=STYPE_IN,
                                                           schema=SCHEMA, start=s, end=e))
            except Exception as exc:                                  # e.g. 422 symbology_invalid_request
                log(f"[fut-dl] {symbol_for(r)} {y}: not resolvable ({_short(exc)})")
    return out


def _short(exc: Exception) -> str:
    msg = str(getattr(exc, "message", "") or exc).strip().splitlines()
    return f"{type(exc).__name__}: {msg[0][:120] if msg else ''}"


def probe(client, roots: Sequence[str], years: Sequence[int], rolls: Sequence[str] = ("v", "c", "n")) -> Dict[str, Any]:
    """Free symbology check: which roll rule resolves for each root in each year (first two weeks of January)."""
    res: Dict[str, Any] = {}
    for r in roots:
        for roll in rolls:
            ok = []
            for y in years:
                year_range(y)
                try:
                    m = client.symbology.resolve(dataset=DATASET, symbols=[f"{r}.{roll}.0"], stype_in=STYPE_IN,
                                                 stype_out="instrument_id", start_date=f"{y}-01-02", end_date=f"{y}-01-16")
                    ok.append(y if (m or {}).get("result") else -y)
                except Exception:
                    ok.append(-y)
            res[f"{r}.{roll}.0"] = {"resolved": [y for y in ok if y > 0], "failed": [-y for y in ok if y < 0]}
    return res


def to_bars(store):
    """DBNStore -> tidy bar frame (prices as float; ts_utc = bar start, UTC)."""
    df = store.to_df()
    df = df.reset_index()
    ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
    out = df.rename(columns={ts_col: "ts_utc"})
    if "symbol" in out.columns:
        out = out.rename(columns={"symbol": "contract"})
    keep = [c for c in ("ts_utc", "open", "high", "low", "close", "volume", "instrument_id", "contract") if c in out.columns]
    out = out[keep].sort_values("ts_utc").reset_index(drop=True)
    if len(out) and out["ts_utc"].max() >= datetime(HOLDOUT_START.year, 1, 1, tzinfo=timezone.utc):
        raise SystemExit("received 2026+ rows: refusing to store them")
    return out


def _load_store(path: Path):
    import databento as db
    return db.DBNStore.from_file(path)


def download(client, root_dir: Path, roots: Sequence[str], years: Sequence[int], costs: Dict[str, Dict[int, float]],
             log: Callable[[str], None]) -> Dict[str, Any]:
    base = root_dir / "futures"
    done = skipped = 0
    for r in roots:
        for y in years:
            if y not in costs.get(r, {}):
                continue
            raw = base / "raw" / TF / r / f"{y}.dbn.zst"
            pq = base / "bars" / TF / r / f"{y}.parquet"
            man = base / "manifests" / TF / f"{r}_{y}.json"
            if man.exists() and pq.exists() and raw.exists():
                m = json.loads(man.read_text(encoding="utf-8"))
                if m.get("parquet_sha256") == sha256_file(pq):
                    skipped += 1
                    continue
            for p in (raw, pq, man):
                p.parent.mkdir(parents=True, exist_ok=True)
            s, e = year_range(y)
            tmp = raw.with_name(raw.name + ".part")
            client.timeseries.get_range(dataset=DATASET, symbols=[symbol_for(r)], stype_in=STYPE_IN, schema=SCHEMA,
                                        start=s, end=e, path=str(tmp))
            tmp.replace(raw)
            bars = to_bars(_load_store(raw))
            if bars.empty:
                log(f"[fut-dl] {r} {y}: 0 bars returned")
            tpq = pq.with_name(pq.name + ".part")
            bars.to_parquet(tpq, compression="zstd")
            tpq.replace(pq)
            man.write_text(json.dumps({
                "version": VERSION, "dataset": DATASET, "schema": SCHEMA, "symbol": symbol_for(r), "stype_in": STYPE_IN,
                "start": s, "end": e, "rows": int(len(bars)),
                "contracts": sorted(map(str, bars["contract"].unique())) if "contract" in bars else [],
                "raw_path": str(raw.relative_to(root_dir)), "raw_sha256": sha256_file(raw),
                "parquet_path": str(pq.relative_to(root_dir)), "parquet_sha256": sha256_file(pq),
                "estimated_cost_usd": costs.get(r, {}).get(y),
                "downloaded_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, indent=2), encoding="utf-8")
            done += 1
            log(f"[fut-dl] {r} {y}: {len(bars):,} bars")
    return {"downloaded": done, "skipped": skipped}


def verify(root_dir: Path) -> Dict[str, Any]:
    bad, ok = [], 0
    for man in sorted((root_dir / "futures" / "manifests" / TF).glob("*.json")):
        m = json.loads(man.read_text(encoding="utf-8"))
        for k in ("raw", "parquet"):
            p = root_dir / m[f"{k}_path"]
            if not p.exists() or sha256_file(p) != m[f"{k}_sha256"]:
                bad.append(f"{man.stem}:{k}")
        ok += 1
    return {"manifests": ok, "hash_mismatch": len(bad), "bad": bad[:20]}


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None, client=None) -> int:
    out = stdout or sys.stdout
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    ap = argparse.ArgumentParser(prog="python -m ml_data.pipeline.futures_databento", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--tf", choices=("1m", "1d"), default="1m", help="1m (default) or 1d daily bars")
    ap.add_argument("--roots", default=None, help="comma list; default = the 8 intraday roots (1m) or 28 daily roots (1d)")
    ap.add_argument("--start-year", type=int, default=START_YEAR)
    ap.add_argument("--end-year", type=int, default=END_YEAR)
    ap.add_argument("--download", action="store_true", help="download after the cost check")
    ap.add_argument("--max-cost", type=float, default=0.0, help="refuse to download above this total (USD)")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--roll", choices=("v", "c", "n"), default="v", help="continuous roll rule (default v = volume)")
    ap.add_argument("--probe", action="store_true", help="free check of which roll rules resolve per root and year")
    a = ap.parse_args(argv)
    global SCHEMA, TF
    TF = a.tf
    SCHEMA = "ohlcv-1d" if TF == "1d" else "ohlcv-1m"
    from .pilot_o2_cli import validate_destination_root
    root_dir = validate_destination_root(Path(a.root))
    if a.verify:
        log(json.dumps(verify(root_dir)))
        return 0
    if a.end_year >= HOLDOUT_START.year:
        raise SystemExit("--end-year must be <= 2025: 2026+ is the holdout")
    roots = [r.strip().upper() for r in (a.roots or ",".join(ROOTS_1D if TF == "1d" else ROOTS)).split(",") if r.strip()]
    years = list(range(a.start_year, a.end_year + 1))
    global ROLL
    ROLL = a.roll
    client = client or get_client()
    if a.probe:
        for sym, v in probe(client, roots, years).items():
            log(f"[fut-dl] {sym:9s} resolves: {v['resolved'] or '-'}  fails: {v['failed'] or '-'}")
        return 0
    costs = estimate(client, roots, years, log)
    total = sum(v for d in costs.values() for v in d.values())
    for r in roots:
        log(f"[fut-dl] {r:4s} ({symbol_for(r)}): ${sum(costs[r].values()):.2f} for {len(costs[r])}/{len(years)} years")
    log(f"[fut-dl] total estimate for {len(roots)} roots x {len(years)} years ({SCHEMA}): ${total:.2f}")
    if not a.download:
        log("[fut-dl] estimate only. To download: add --download --max-cost <usd> (>= the total above)")
        return 0
    if total > a.max_cost:
        raise SystemExit(f"estimate ${total:.2f} is above --max-cost ${a.max_cost:.2f}: nothing downloaded")
    t0 = time.time()
    res = download(client, root_dir, roots, years, costs, log)
    log(f"[fut-dl] done: {res} ({time.time() - t0:.0f}s); now run with --verify")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
