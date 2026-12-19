"""Download NSE F&O daily bhavcopies (free, nsearchives.nseindia.com) and keep the NIFTY / BANKNIFTY index futures and
options rows (OHLC, settle, open interest, contracts per strike and expiry), resumable.

    python -m ml_data.pipeline.nse_fo_bhavcopy --root E:\\trading-bot\\us_equity_store --probe
    python -m ml_data.pipeline.nse_fo_bhavcopy --root E:\\trading-bot\\us_equity_store --download
    python -m ml_data.pipeline.nse_fo_bhavcopy --root E:\\trading-bot\\us_equity_store --verify

Owner, 19 Dec 2026: the gamma-exposure (GEX) research needs daily open interest per strike, which NSE publishes free
in the F&O bhavcopy. Two formats:
* old ``fo<DD><MON><YYYY>bhav.csv.zip`` under ``content/historical/DERIVATIVES/<YYYY>/<MON>/`` (until mid-2024);
* UDiFF ``BhavCopy_NSE_FO_0_0_0_<YYYYMMDD>_F_0000.csv.zip`` under ``content/fo/`` (since July 2024).
Each date tries the expected format first and the other one second; a 404 on both is a holiday.

Rules: 2015..2025 only (**2026+ is never requested**); ~1 request a second; data stays in the local store
(``<root>/india/fo_bhav/<year>.parquet`` + ``manifests/fo_bhav/<year>.json``), never in git, never redistributed.
Paper research only.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

VERSION = "nse-fo-bhav-1.0.0"
BASE = "https://nsearchives.nseindia.com"
SYMBOLS = ("NIFTY", "BANKNIFTY")
START_YEAR, END_YEAR = 2015, 2025
HOLDOUT_START = date(2026, 1, 1)
UDIFF_FROM = date(2024, 7, 8)
PAUSE_S = 1.0
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/126.0 Safari/537.36",
           "Accept": "*/*", "Referer": "https://www.nseindia.com/"}
COLS = ["date", "symbol", "inst", "expiry", "strike", "open", "high", "low", "close", "settle", "oi", "chg_oi",
        "contracts", "underlying"]


def old_url(d: date) -> str:
    mon = d.strftime("%b").upper()
    return f"{BASE}/content/historical/DERIVATIVES/{d.year}/{mon}/fo{d.day:02d}{mon}{d.year}bhav.csv.zip"


def udiff_url(d: date) -> str:
    return f"{BASE}/content/fo/BhavCopy_NSE_FO_0_0_0_{d.strftime('%Y%m%d')}_F_0000.csv.zip"


def urls_for(d: date) -> List[str]:
    return [udiff_url(d), old_url(d)] if d >= UDIFF_FROM else [old_url(d), udiff_url(d)]


RETRIES = 3


def http_get(url: str, timeout: float = 30.0, sleep: Callable[[float], None] = time.sleep,
             opener: Optional[Callable] = None) -> Optional[bytes]:
    """Bytes, or None for a 404 (no file that day). A dropped connection or a server error is retried
    RETRIES times (5, 10, 15 s apart); anything else raises."""
    import http.client
    import socket
    req = urllib.request.Request(url, headers=HEADERS)
    op = opener or urllib.request.urlopen
    for attempt in range(RETRIES + 1):
        try:
            with op(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code < 500 or attempt == RETRIES:
                raise
        except (http.client.IncompleteRead, ConnectionError, socket.timeout, TimeoutError,
                urllib.error.URLError):
            if attempt == RETRIES:
                raise
        sleep(5.0 * (attempt + 1))
    return None


def _num(v) -> Optional[float]:
    try:
        s = str(v).strip().replace(",", "")
        return float(s) if s not in ("", "-", "nan", "None") else None
    except ValueError:
        return None


def _date(v: str) -> Optional[str]:
    v = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d-%m-%Y"):
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse(csv_bytes: bytes, d: date) -> List[Dict[str, Any]]:
    """Keep NIFTY / BANKNIFTY index futures and options from either format."""
    import csv
    text = csv_bytes.decode("utf-8-sig", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return []
    keys = {k.strip(): k for k in rows[0]}
    out = []
    if "TckrSymb" in keys:                                     # UDiFF
        g = lambda r, k: r.get(keys.get(k, k))  # noqa: E731
        for r in rows:
            tp, sym = (g(r, "FinInstrmTp") or "").strip(), (g(r, "TckrSymb") or "").strip()
            if sym not in SYMBOLS or tp not in ("IDO", "IDF"):
                continue
            inst = "FUT" if tp == "IDF" else (g(r, "OptnTp") or "").strip()
            out.append({"date": d.isoformat(), "symbol": sym, "inst": inst, "expiry": _date(g(r, "XpryDt") or ""),
                        "strike": _num(g(r, "StrkPric")) or 0.0, "open": _num(g(r, "OpnPric")),
                        "high": _num(g(r, "HghPric")), "low": _num(g(r, "LwPric")), "close": _num(g(r, "ClsPric")),
                        "settle": _num(g(r, "SttlmPric")), "oi": _num(g(r, "OpnIntrst")),
                        "chg_oi": _num(g(r, "ChngInOpnIntrst")), "contracts": _num(g(r, "TtlTradgVol")),
                        "underlying": _num(g(r, "UndrlygPric"))})
    elif "INSTRUMENT" in keys:                                 # old format
        g = lambda r, k: r.get(keys.get(k, k))  # noqa: E731
        for r in rows:
            ins, sym = (g(r, "INSTRUMENT") or "").strip(), (g(r, "SYMBOL") or "").strip()
            if sym not in SYMBOLS or ins not in ("OPTIDX", "FUTIDX"):
                continue
            inst = "FUT" if ins == "FUTIDX" else (g(r, "OPTION_TYP") or "").strip()
            out.append({"date": d.isoformat(), "symbol": sym, "inst": inst, "expiry": _date(g(r, "EXPIRY_DT") or ""),
                        "strike": _num(g(r, "STRIKE_PR")) or 0.0, "open": _num(g(r, "OPEN")),
                        "high": _num(g(r, "HIGH")), "low": _num(g(r, "LOW")), "close": _num(g(r, "CLOSE")),
                        "settle": _num(g(r, "SETTLE_PR")), "oi": _num(g(r, "OPEN_INT")),
                        "chg_oi": _num(g(r, "CHG_IN_OI")), "contracts": _num(g(r, "CONTRACTS")), "underlying": None})
    else:
        raise ValueError("unknown bhavcopy format: " + ",".join(list(keys)[:8]))
    return out


def unzip(blob: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        return z.read(name)


def fetch_day(d: date, get: Callable[[str], Optional[bytes]]) -> Optional[Dict[str, Any]]:
    """{"url", "sha256", "rows"} or None (holiday / not published)."""
    if d >= HOLDOUT_START:
        raise SystemExit("refusing: 2026+ is the holdout")
    for u in urls_for(d):
        blob = get(u)
        if blob:
            return {"url": u, "sha256": hashlib.sha256(blob).hexdigest(), "rows": parse(unzip(blob), d)}
    return None


def weekdays(y: int):
    d = date(y, 1, 1)
    while d.year == y:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def download_year(root: Path, y: int, get, out: TextIO, sleep=time.sleep, force: bool = False) -> Dict[str, Any]:
    import pandas as pd
    base = root / "india"
    path, man = base / "fo_bhav" / f"{y}.parquet", base / "manifests" / "fo_bhav" / f"{y}.json"
    if path.exists() and man.exists() and not force:
        print(f"  {y}: already there, skipped", file=out)
        return json.loads(man.read_text())
    rows, days, holidays, sources = [], [], [], {}
    for i, d in enumerate(weekdays(y)):
        if i:
            sleep(PAUSE_S)
        r = fetch_day(d, get)
        if r is None:
            holidays.append(d.isoformat())
            continue
        rows += r["rows"]
        days.append(d.isoformat())
        sources[d.isoformat()] = {"url": r["url"].rsplit("/", 1)[-1], "sha256": r["sha256"], "rows": len(r["rows"])}
        if len(days) % 50 == 0:
            print(f"  {y}: {len(days)} days so far", file=out, flush=True)
    df = pd.DataFrame(rows, columns=COLS)
    path.parent.mkdir(parents=True, exist_ok=True)
    man.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    m = {"version": VERSION, "year": y, "days": len(days), "no_file_days": holidays, "rows": int(len(df)),
         "sha256": sha256_file(path), "sources": sources,
         "written_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    man.write_text(json.dumps(m, indent=1))
    print(f"  {y}: {len(days)} trading days, {len(df)} rows, {len(holidays)} weekdays without a file", file=out)
    return m


def verify(root: Path) -> Dict[str, int]:
    ok = bad = 0
    for man in sorted((root / "india" / "manifests" / "fo_bhav").glob("*.json")):
        m = json.loads(man.read_text())
        p = root / "india" / "fo_bhav" / f"{m['year']}.parquet"
        ok, bad = (ok + 1, bad) if p.exists() and sha256_file(p) == m["sha256"] else (ok, bad + 1)
    return {"files_ok": ok, "hash_mismatch": bad}


def probe(get, out: TextIO) -> Dict[str, Any]:
    res = {}
    for d in (date(2016, 1, 4), date(2020, 6, 1), date(2023, 12, 1), date(2024, 5, 2), date(2024, 7, 10),
              date(2025, 6, 2)):
        try:
            r = fetch_day(d, get)
            res[d.isoformat()] = None if r is None else {
                "file": r["url"].rsplit("/", 1)[-1], "rows": len(r["rows"]),
                "symbols": sorted({x["symbol"] for x in r["rows"]}),
                "options_with_oi": sum(1 for x in r["rows"] if x["inst"] in ("CE", "PE") and (x["oi"] or 0) > 0)}
        except Exception as e:
            res[d.isoformat()] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        print(f"  {d}: {res[d.isoformat()]}", file=out, flush=True)
        time.sleep(PAUSE_S)
    return res


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None, get=None, sleep=time.sleep) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="nse_fo_bhavcopy", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--years", default=f"{START_YEAR}-{END_YEAR}")
    gx = ap.add_mutually_exclusive_group(required=True)
    gx.add_argument("--probe", action="store_true")
    gx.add_argument("--download", action="store_true")
    gx.add_argument("--verify", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    y0, _, y1 = a.years.partition("-")
    years = list(range(int(y0), int(y1 or y0) + 1))
    if max(years) >= HOLDOUT_START.year:
        raise SystemExit("refusing: 2026+ is the holdout")
    if min(years) < START_YEAR:
        raise SystemExit(f"years start at {START_YEAR}")
    get = get or http_get
    if a.verify:
        print(json.dumps(verify(a.root)), file=out)
        return 0
    if a.probe:
        probe(get, out)
        return 0
    t0 = time.time()
    for y in years:
        download_year(a.root, y, get, out, sleep=sleep, force=a.force)
    print(f"[bhav] done in {time.time() - t0:.0f}s. Now run --verify.", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
