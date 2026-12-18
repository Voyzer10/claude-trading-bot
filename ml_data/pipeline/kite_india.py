"""Download Indian index history from Zerodha Kite Connect (paid ₹500/month plan) into the local store, resumable.

    python -m ml_data.pipeline.kite_india --root E:\\trading-bot\\us_equity_store --probe       # what is there?
    python -m ml_data.pipeline.kite_india --root E:\\trading-bot\\us_equity_store --download    # fetch everything
    python -m ml_data.pipeline.kite_india --root E:\\trading-bot\\us_equity_store --verify      # re-hash files

Owner, 18 Dec 2026: a separate research track for Nifty 50 and Bank Nifty F&O (legal for Indian residents).
Paper research only; nothing here can place an order: the client below can call exactly two Kite endpoints,
``POST /session/token`` (login) and ``GET /instruments/historical/...`` / ``GET /instruments/NFO`` (data).

What Kite gives (Zerodha forum / support, checked 18 Dec 2026):
* index **spot** intraday candles (1/5-minute) from 2015 (no volume for an index): ``NIFTY 50`` (token 256265) and
  ``NIFTY BANK`` (260105). This is the intraday research data; futures are proxied by spot.
* **continuous futures** day candles (expired contracts stitched), with open interest. Intraday data of expired
  futures and any expired option data are NOT available.
* request limits: 60 days per 1-minute request, 100 per 5-minute, 2000 per day request, 3 requests a second.

Rules:
* 2015-01-01 .. 2025-12-31 only. **2026+ is never requested** (the holdout).
* API key / secret / access token come from hidden prompts (or ``KITE_API_KEY`` / ``KITE_API_SECRET`` /
  ``KITE_ACCESS_TOKEN`` in the environment); they are never printed, logged or written to disk.
* Layout under ``<root>/india/``: ``bars/<tf>/<SYM>/<year>.parquet`` (tf 5m by default, owner 18 Dec 2026; 1m optional) (ts IST, open, high, low, close, volume),
  ``bars/1d_fut/<SYM>.parquet`` (ts, OHLC, volume, oi) and ``manifests/...json`` (rows, sha256, request).
  Market data never goes into git and is never redistributed.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

API = "https://api.kite.trade"
LOGIN = "https://kite.zerodha.com/connect/login?v=3&api_key=%s"
VERSION = "kite-india-1.0.0"
SPOT = {"NIFTY": 256265, "BANKNIFTY": 260105}        # NSE: "NIFTY 50", "NIFTY BANK"
FUT_NAME = {"NIFTY": "NIFTY", "BANKNIFTY": "BANKNIFTY"}  # NFO instrument "name"
START_YEAR, END_YEAR = 2015, 2025
HOLDOUT_START = date(2026, 1, 1)
TF = {"5m": ("5minute", 100), "1m": ("minute", 60)}   # --tf -> (Kite interval, max days a request)
DEFAULT_TF = "5m"
DAY_CHUNK_DAYS = 2000
PAUSE_S = 0.4                                      # < 3 requests a second

ALLOWED = [("GET", r"/instruments/historical/\d+/(minute|5minute|day)"), ("GET", r"/instruments/NFO"),
           ("POST", r"/session/token")]


class KiteError(Exception):
    pass


def _allowed(method: str, path: str) -> bool:
    return any(m == method and re.fullmatch(p, path) for m, p in ALLOWED)


class Kite:
    """Minimal read-only Kite client. ``opener`` is injectable for tests."""

    def __init__(self, api_key: str, access_token: str = "", opener: Optional[Callable] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api_key, self.access_token = api_key, access_token
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self.requests = 0

    def call(self, method: str, path: str, params: Optional[dict] = None, data: Optional[dict] = None,
             raw: bool = False):
        if not _allowed(method, path):
            raise KiteError(f"blocked: {method} {path} is not a read-only data endpoint")
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        body = urllib.parse.urlencode(data).encode() if data else None
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("X-Kite-Version", "3")
        if self.access_token:
            req.add_header("Authorization", f"token {self.api_key}:{self.access_token}")
        for attempt in range(4):
            if self.requests:
                self._sleep(PAUSE_S)
            self.requests += 1
            try:
                with self._open(req, timeout=60) as r:
                    text = r.read().decode()
                break
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:300]
                if e.code == 429 and attempt < 3:
                    self._sleep(2.0 * (attempt + 1))
                    continue
                if e.code == 403:
                    raise KiteError("403: session expired or no historical-data permission (log in again)") from None
                raise KiteError(f"HTTP {e.code}: {msg}") from None
        if raw:
            return text
        doc = json.loads(text)
        if doc.get("status") != "success":
            raise KiteError(doc.get("message") or "Kite error")
        return doc["data"]

    def login(self, api_secret: str, request_token: str) -> None:
        checksum = hashlib.sha256((self.api_key + request_token + api_secret).encode()).hexdigest()
        d = self.call("POST", "/session/token",
                      data={"api_key": self.api_key, "request_token": request_token, "checksum": checksum})
        self.access_token = d["access_token"]

    def candles(self, token: int, interval: str, start: datetime, end: datetime, continuous: bool = False,
                oi: bool = False) -> List[list]:
        if end.date() >= HOLDOUT_START or start.date() >= HOLDOUT_START:
            raise SystemExit("refusing: a request reaches into the 2026+ holdout")
        p = {"from": start.strftime("%Y-%m-%d %H:%M:%S"), "to": end.strftime("%Y-%m-%d %H:%M:%S"),
             "continuous": int(continuous), "oi": int(oi)}
        return self.call("GET", f"/instruments/historical/{int(token)}/{interval}", params=p)["candles"]

    def nfo_futures(self) -> List[Dict[str, str]]:
        import csv
        import io
        rows = csv.DictReader(io.StringIO(self.call("GET", "/instruments/NFO", raw=True)))
        return [r for r in rows if r.get("instrument_type") == "FUT"]


def request_token_from(text: str) -> Optional[str]:
    t = (text or "").strip()
    m = re.search(r"request_token=([A-Za-z0-9]+)", t)
    if m:
        return m.group(1)
    return t if re.fullmatch(r"[A-Za-z0-9]{8,64}", t) else None


def chunks(start: date, end: date, days: int):
    """[start, end] inclusive, in windows of at most ``days`` days."""
    cur = start
    while cur <= end:
        stop = min(end, cur + timedelta(days=days - 1))
        yield cur, stop
        cur = stop + timedelta(days=1)


def to_frame(candles: List[list], oi: bool = False):
    import pandas as pd
    cols = ["ts", "open", "high", "low", "close", "volume"] + (["oi"] if oi else [])
    df = pd.DataFrame([c[:len(cols)] for c in candles], columns=cols)
    if df.empty:
        return df
    df["ts"] = pd.to_datetime(df["ts"]).dt.tz_convert("Asia/Kolkata")
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _write(df, path: Path, manifest: Path, request: Dict[str, Any]) -> Dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    m = {"version": VERSION, "file": str(path.name), "rows": int(len(df)), "sha256": sha256_file(path),
         "first": str(df["ts"].iloc[0]) if len(df) else None, "last": str(df["ts"].iloc[-1]) if len(df) else None,
         "request": request, "written_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    manifest.write_text(json.dumps(m, indent=2))
    return m


def intraday_year(kite: Kite, sym: str, year: int, tf: str = DEFAULT_TF):
    import pandas as pd
    interval, days = TF[tf]
    parts = []
    for a, b in chunks(date(year, 1, 1), date(year, 12, 31), days):
        c = kite.candles(SPOT[sym], interval, datetime(a.year, a.month, a.day, 9, 0),
                         datetime(b.year, b.month, b.day, 15, 30))
        if c:
            parts.append(to_frame(c))
    if not parts:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    return pd.concat(parts).drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def front_future(futs: List[Dict[str, str]], name: str) -> Dict[str, str]:
    rows = sorted((r for r in futs if r.get("name") == name and r.get("segment") == "NFO-FUT"),
                  key=lambda r: r["expiry"])
    if not rows:
        raise KiteError(f"no live {name} future in the NFO instrument list")
    return rows[0]


def futures_daily(kite: Kite, sym: str, token: int):
    import pandas as pd
    parts = []
    for a, b in chunks(date(START_YEAR, 1, 1), date(END_YEAR, 12, 31), DAY_CHUNK_DAYS):
        c = kite.candles(token, "day", datetime(a.year, a.month, a.day), datetime(b.year, b.month, b.day, 23, 59),
                         continuous=True, oi=True)
        if c:
            parts.append(to_frame(c, oi=True))
    return pd.concat(parts).drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def probe(kite: Kite, syms: Sequence[str], years: Sequence[int], out: TextIO, tf: str = DEFAULT_TF) -> Dict[str, Any]:
    """One week of intraday candles at the start of each year: which years have data, and how many bars a day."""
    res: Dict[str, Any] = {}
    for s in syms:
        for y in years:
            a = date(y, 1, 5)
            try:
                c = kite.candles(SPOT[s], TF[tf][0], datetime(y, 1, 5, 9, 0), datetime(y, 1, 11, 15, 30))
                days = len({x[0][:10] for x in c})
                res[f"{s}_{y}"] = {"bars": len(c), "days": days, "first": c[0][0] if c else None}
            except KiteError as e:
                res[f"{s}_{y}"] = {"error": str(e)[:120]}
            print(f"  {s} {y} (week of {a}): {res[f'{s}_{y}']}", file=out)
    return res


def download(kite: Kite, root: Path, syms: Sequence[str], years: Sequence[int], out: TextIO,
             futures: bool = True, force: bool = False, tf: str = DEFAULT_TF) -> Dict[str, Any]:
    base = root / "india"
    done: Dict[str, Any] = {}
    for s in syms:
        for y in years:
            path = base / "bars" / tf / s / f"{y}.parquet"
            man = base / "manifests" / tf / f"{s}_{y}.json"
            if path.exists() and man.exists() and not force:
                print(f"  {s} {y}: already there, skipped", file=out)
                continue
            t0 = time.time()
            df = intraday_year(kite, s, y, tf)
            m = _write(df, path, man, {"symbol": s, "token": SPOT[s], "interval": TF[tf][0], "year": y})
            done[f"{s}_{y}"] = m["rows"]
            print(f"  {s} {y}: {m['rows']} bars ({time.time() - t0:.0f}s)", file=out)
    if futures:
        futs = kite.nfo_futures()
        for s in syms:
            f = front_future(futs, FUT_NAME[s])
            df = futures_daily(kite, s, int(f["instrument_token"]))
            m = _write(df, base / "bars" / "1d_fut" / f"{s}.parquet", base / "manifests" / "1d_fut" / f"{s}.json",
                       {"symbol": s, "via": f["tradingsymbol"], "interval": "day", "continuous": 1,
                        "from": f"{START_YEAR}-01-01", "to": f"{END_YEAR}-12-31"})
            done[f"{s}_fut_1d"] = m["rows"]
            print(f"  {s} continuous futures (day): {m['rows']} bars, {m['first']} .. {m['last']}", file=out)
    return done


def verify(root: Path) -> Dict[str, int]:
    ok = bad = 0
    for man in sorted((root / "india" / "manifests").rglob("*.json")):
        m = json.loads(man.read_text())
        sub = man.parent.name
        name = man.stem
        if sub in TF:
            sym, year = name.rsplit("_", 1)
            p = root / "india" / "bars" / sub / sym / f"{year}.parquet"
        else:
            p = root / "india" / "bars" / sub / f"{name}.parquet"
        if p.exists() and sha256_file(p) == m["sha256"]:
            ok += 1
        else:
            bad += 1
    return {"files_ok": ok, "hash_mismatch": bad}


def connect(stdout: TextIO, prompt: Callable[[str], str] = getpass.getpass) -> Kite:
    """Keys from the environment or hidden prompts. Either an access token (from today's login), or the login:
    open the URL, sign in, paste the address of the page it lands on. Nothing is printed or saved."""
    key = os.environ.get("KITE_API_KEY") or prompt("Kite API key (hidden): ").strip()
    tok = os.environ.get("KITE_ACCESS_TOKEN") or ""
    kite = Kite(key, tok)
    if tok:
        return kite
    secret = os.environ.get("KITE_API_SECRET") or prompt("Kite API secret (hidden): ").strip()
    print("Open this link, log in to Zerodha, then paste the WHOLE address of the page it lands on:", file=stdout)
    print("  " + LOGIN % key, file=stdout)
    rt = request_token_from(prompt("Address after login (hidden): "))
    if not rt:
        raise SystemExit("no request_token in that text")
    kite.login(secret, rt)
    print("Logged in (token kept in memory only). Note: reconnect Zerodha on the dashboard afterwards if the "
          "VPS ticker stops.", file=stdout)
    return kite


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None, kite: Optional[Kite] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="kite_india", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--symbols", default=",".join(SPOT))
    ap.add_argument("--years", default=f"{START_YEAR}-{END_YEAR}")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--probe", action="store_true")
    g.add_argument("--download", action="store_true")
    g.add_argument("--verify", action="store_true")
    ap.add_argument("--no-futures", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--tf", choices=sorted(TF), default=DEFAULT_TF, help="intraday bar size (default 5m)")
    a = ap.parse_args(argv)
    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    for s in syms:
        if s not in SPOT:
            raise SystemExit(f"unknown symbol {s} (choose from {', '.join(SPOT)})")
    y0, _, y1 = a.years.partition("-")
    years = list(range(int(y0), int(y1 or y0) + 1))
    if max(years) >= HOLDOUT_START.year:
        raise SystemExit("refusing: 2026+ is the holdout")
    if min(years) < START_YEAR:
        raise SystemExit(f"Kite minute data starts in {START_YEAR}")
    if a.verify:
        print(json.dumps(verify(a.root)), file=out)
        return 0
    kite = kite or connect(out)
    if a.probe:
        probe(kite, syms, years, out, a.tf)
        print(f"[kite] probe done, {kite.requests} requests", file=out)
        return 0
    t0 = time.time()
    download(kite, a.root, syms, years, out, futures=not a.no_futures, force=a.force, tf=a.tf)
    print(f"[kite] download done, {kite.requests} requests, {time.time() - t0:.0f}s. "
          f"Now run --verify.", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
