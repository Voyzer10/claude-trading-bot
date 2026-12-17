"""US futures "macro 08:30" forward paper test (owner, 17 Dec 2026). Simulated only: no broker, no orders.

    python -m ml_shadow.futures_macro --loop        # systemd: trader-ml-futures
    python -m ml_shadow.futures_macro --once

The rule is the pre-registered ``macro_830`` strategy of ``ml_data/research/futures_v2.py`` (dev FAIL: t 1.09 < 2.5;
this is a forward test, not a strategy), frozen:

* ES, NQ, ZN volume-ranked front contracts (Databento ``ROOT.v.0``, CME Globex 1-minute bars).
* move = close at 08:35 ET / close at 08:30 ET - 1 (same contract); z = move / median |move| of the previous 60
  sessions (at least 40). If |z| >= K = 8 (the value the walk-forward chose last, on 2022), follow the move: enter at
  the 08:35 bar's open, exit at the close of the bar ending 09:30. At most 3 trades a day (by |z|).
* Cost per side = (1 tick slippage + $0.85 commission; ZN full contract $2.50) / micro-contract notional.
* Daily P&L = sum of net trade returns / 3. A coin-flip side on the same trades is the baseline.

The day is evaluated once Databento's historical feed covers 09:31 ET (usually minutes later): the decision uses
only bars up to 08:35 and fills at the 08:35 open, exactly as in the backtest. Databento HTTP API, pure Python
(urllib), key from ``DATABENTO_API_KEY`` (never printed). Every request is priced first (free) and refused above
$0.50; spend is capped at $5 a month. Files: ``<ml_dir>/futures_macro/``. The global ML kill switch / pause and
``control.json`` {"enabled": false} stop new trades.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import get_ml_dir, read_json, write_json_atomic
from .features_lite import NY_TZ

UTC = timezone.utc
LEDGER_DIR = "futures_macro"
STRATEGY_ID = "futures_macro_830_v1"
ROOTS = ("ES", "NQ", "ZN")
K = 8.0
SCALE_DAYS, SCALE_MIN = 60, 40
MAX_TRADES_DAY, SLOTS = 3, 3
SPEC = {"ES": (5, 0.25, 0.85), "NQ": (2, 0.25, 0.85), "ZN": (1000, 1 / 64, 2.50)}   # mult, tick, commission/side
SLIP_TICKS = 1.0
DATASET, SCHEMA, STYPE = "GLBX.MDP3", "ohlcv-1m", "continuous"
API = "https://hist.databento.com/v0/"
MAX_REQUEST_USD, MONTHLY_CAP_USD = 0.50, 5.0
BOOTSTRAP_DAYS = 100
CATCH_UP_DAYS = 5

Bar = Dict[str, Any]              # {"t": datetime (bar start, UTC), "o", "c", "iid"}
Fetcher = Callable[[str, datetime, datetime], List[Bar]]


# ------------------------------------------------------------------------------------------------------- Databento

class Databento:
    """Minimal Databento historical HTTP client (market data reads only)."""

    def __init__(self, key: Optional[str] = None, timeout: float = 60.0) -> None:
        self.key = key if key is not None else os.environ.get("DATABENTO_API_KEY", "")
        self.timeout = timeout

    def configured(self) -> bool:
        return bool(self.key)

    def _req(self, method: str, params: Mapping[str, str]):
        auth = base64.b64encode(f"{self.key}:".encode()).decode()
        data = urllib.parse.urlencode(params).encode()
        url = API + method
        req = urllib.request.Request(url, data=data, method="POST", headers={"Authorization": f"Basic {auth}"})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def available_end(self) -> Optional[datetime]:
        auth = base64.b64encode(f"{self.key}:".encode()).decode()
        req = urllib.request.Request(API + "metadata.get_dataset_range?" + urllib.parse.urlencode({"dataset": DATASET}),
                                     headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            doc = json.loads(r.read().decode())
        end = ((doc.get("schema") or {}).get(SCHEMA) or {}).get("end") or doc.get("end")
        return _parse_ts(end)

    def cost(self, symbol: str, start: datetime, end: datetime) -> float:
        with self._req("metadata.get_cost", self._params(symbol, start, end)) as r:
            return float(json.loads(r.read().decode()))

    def bars(self, symbol: str, start: datetime, end: datetime) -> List[Bar]:
        p = dict(self._params(symbol, start, end), encoding="json", pretty_px="true", pretty_ts="true",
                 map_symbols="true", compression="none")
        out: List[Bar] = []
        with self._req("timeseries.get_range", p) as r:
            for line in r:
                line = line.strip()
                if line:
                    b = _parse_record(json.loads(line))
                    if b:
                        out.append(b)
        return out

    @staticmethod
    def _params(symbol: str, start: datetime, end: datetime) -> Dict[str, str]:
        return {"dataset": DATASET, "symbols": symbol, "schema": SCHEMA, "stype_in": STYPE,
                "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _parse_ts(s: Any) -> Optional[datetime]:
    if not s:
        return None
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(float(s) / 1e9, tz=UTC)
    s = str(s).replace("Z", "")
    base, _, frac = s.partition(".")
    try:
        d = datetime.fromisoformat(base[:19])
    except ValueError:
        return None
    return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)


def _parse_record(rec: Mapping[str, Any]) -> Optional[Bar]:
    hd = rec.get("hd") or {}
    t = _parse_ts(hd.get("ts_event", rec.get("ts_event")))
    try:
        o, c = float(rec["open"]), float(rec["close"])
        iid = int(hd.get("instrument_id", rec.get("instrument_id", -1)))
    except (KeyError, TypeError, ValueError):
        return None
    if t is None:
        return None
    if abs(o) > 1e7:                      # fixed-point prices (1e-9) if pretty_px was ignored
        o, c = o / 1e9, c / 1e9
    return {"t": t, "o": o, "c": c, "iid": iid}


# ------------------------------------------------------------------------------------------------------ rule logic

def et(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=NY_TZ).astimezone(UTC)


def close_at(bars: Sequence[Bar], t: datetime) -> Tuple[Optional[float], int]:
    """Close of the last 1m bar ending at or before t, at most 5 minutes stale (research Bars.close_at)."""
    best = None
    for b in bars:
        end = b["t"] + timedelta(minutes=1)
        if end <= t and t - end <= timedelta(minutes=5) and (best is None or b["t"] > best["t"]):
            best = b
    return (best["c"], best["iid"]) if best else (None, -1)


def open_at(bars: Sequence[Bar], t: datetime) -> Tuple[Optional[float], int]:
    best = None
    for b in bars:
        if b["t"] >= t and b["t"] - t < timedelta(minutes=5) and (best is None or b["t"] < best["t"]):
            best = b
    return (best["o"], best["iid"]) if best else (None, -1)


def day_move(bars: Sequence[Bar], day: date) -> Dict[str, Any]:
    """The 08:30 -> 08:35 move and the 08:35 -> 09:30 trade prices, or a reason why not (roll, missing bars)."""
    c0, i0 = close_at(bars, et(day, 8, 30))
    c1, i1 = close_at(bars, et(day, 8, 35))
    eo, ie = open_at(bars, et(day, 8, 35))
    cx, ix = close_at(bars, et(day, 9, 30))
    if None in (c0, c1, eo, cx):
        return {"ok": False, "reason": "MISSING_BARS"}
    if not (i0 == i1 == ie == ix):
        return {"ok": False, "reason": "CONTRACT_ROLL"}
    return {"ok": True, "move": c1 / c0 - 1, "entry_px": eo, "exit_px": cx, "instrument_id": i0}


def scale_from(history: Sequence[Mapping[str, Any]]) -> Optional[float]:
    vals = [abs(h["move"]) for h in history[-SCALE_DAYS:] if h.get("move") is not None]
    return statistics.median(vals) if len(vals) >= SCALE_MIN else None


def cost_side(root: str, price: float) -> float:
    mult, tick, comm = SPEC[root]
    return (SLIP_TICKS * tick * mult + comm) / (price * mult)


def coin_flip(trade_id: str) -> int:
    return 1 if int(hashlib.sha256(trade_id.encode()).hexdigest()[:8], 16) % 2 == 0 else -1


def is_weekday(d: date) -> bool:
    return d.weekday() < 5


# ------------------------------------------------------------------------------------------------------- service

class FuturesMacro:
    def __init__(self, ml_dir: Optional[Path] = None, *, client: Optional[Any] = None,
                 log: Callable[[str], None] = print) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        self.dir = self.ml_dir / LEDGER_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.client = client or Databento()
        self.log = log

    # ---- files
    def _state(self) -> Dict[str, Any]:
        st = read_json(self.dir / "state.json") or {}
        st.setdefault("history", {r: [] for r in ROOTS})
        st.setdefault("done_days", [])
        st.setdefault("spend", {})
        st.setdefault("started", datetime.now(UTC).date().isoformat())
        return st

    def _save(self, st: Dict[str, Any]) -> None:
        write_json_atomic(self.dir / "state.json", st)

    def _append(self, name: str, row: Mapping[str, Any]) -> None:
        with open(self.dir / name, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _error(self, msg: str) -> None:
        try:
            with open(self.dir / "errors.log", "a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now(UTC).isoformat()} {msg}\n")
        except OSError:
            pass

    def _beat(self, status: str, detail: str = "", now: Optional[datetime] = None) -> None:
        now = now or datetime.now(UTC)
        write_json_atomic(self.dir / "heartbeat.json", {"utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": status,
                                                         "detail": detail})

    def _blocked(self) -> Optional[str]:
        ctl = read_json(self.ml_dir / "ml_control.json") or {}
        if ctl.get("kill_switch"):
            return "KILL_SWITCH"
        if ctl.get("paused"):
            return "PAUSED"
        if (read_json(self.dir / "control.json") or {}).get("enabled") is False:
            return "DISABLED"
        return None

    # ---- data with a cost guard
    def _bars(self, st: Dict[str, Any], root: str, start: datetime, end: datetime) -> List[Bar]:
        sym = f"{root}.v.0"
        month = end.strftime("%Y-%m")
        spent = float(st["spend"].get(month, 0.0))
        c = float(self.client.cost(sym, start, end))
        if c > MAX_REQUEST_USD:
            raise RuntimeError(f"cost guard: {sym} {start:%Y-%m-%d}..{end:%Y-%m-%d} would cost ${c:.2f} > ${MAX_REQUEST_USD}")
        if spent + c > MONTHLY_CAP_USD:
            raise RuntimeError(f"cost guard: monthly cap ${MONTHLY_CAP_USD} reached (${spent:.2f} spent)")
        bars = self.client.bars(sym, start, end)
        st["spend"][month] = round(spent + c, 6)
        return bars

    def _bootstrap(self, st: Dict[str, Any], before: date) -> None:
        """Fill the 60-session move history from the 100 calendar days before `before`."""
        for r in ROOTS:
            hist = [h for h in st["history"].get(r, []) if h["date"] < before.isoformat()]
            if sum(1 for h in hist if h.get("move") is not None) >= SCALE_DAYS:
                continue
            self._beat("BOOTSTRAP", f"{r} scale history")
            start = et(before - timedelta(days=BOOTSTRAP_DAYS), 0, 0)
            bars = self._bars(st, r, start, et(before, 0, 0))
            by_day: Dict[date, List[Bar]] = {}
            for b in bars:
                d = b["t"].astimezone(NY_TZ).date()
                if b["t"].astimezone(NY_TZ).hour in (8, 9):
                    by_day.setdefault(d, []).append(b)
            have = {h["date"] for h in hist}
            for d in sorted(by_day):
                if is_weekday(d) and d.isoformat() not in have:
                    m = day_move(by_day[d], d)
                    hist.append({"date": d.isoformat(), "move": m.get("move")})
            st["history"][r] = sorted(hist, key=lambda h: h["date"])[-(SCALE_DAYS + 20):]

    # ---- one day
    def evaluate_day(self, st: Dict[str, Any], day: date) -> Dict[str, Any]:
        self._bootstrap(st, day)
        blocked = self._blocked()
        cands, rows = [], []
        for r in ROOTS:
            bars = self._bars(st, r, et(day, 8, 20), et(day, 9, 31))
            m = day_move(bars, day)
            hist = [h for h in st["history"][r] if h["date"] < day.isoformat()]
            sc = scale_from(hist)
            z = (m["move"] / sc) if (m.get("ok") and sc) else None
            row = {"date": day.isoformat(), "root": r, "ok": m.get("ok"), "reason": m.get("reason"),
                   "move_bps": round(m["move"] * 1e4, 3) if m.get("ok") else None,
                   "scale_bps": round(sc * 1e4, 3) if sc else None, "z": round(z, 3) if z is not None else None}
            rows.append(row)
            if m.get("ok") and z is not None and abs(z) >= K:
                cands.append((abs(z), r, m, z))
            st["history"][r] = sorted([h for h in st["history"][r] if h["date"] != day.isoformat()] +
                                      [{"date": day.isoformat(), "move": m.get("move")}], key=lambda h: h["date"])[-(SCALE_DAYS + 20):]
        cands.sort(reverse=True)
        taken = []
        if not blocked:
            for _, r, m, z in cands[:MAX_TRADES_DAY]:
                side = 1 if m["move"] > 0 else -1
                tid = f"{STRATEGY_ID}|{day.isoformat()}|{r}"
                gross = side * (m["exit_px"] / m["entry_px"] - 1)
                cs = cost_side(r, m["entry_px"])
                flip = coin_flip(tid)
                tr = {"trade_id": tid, "date": day.isoformat(), "root": r, "contract_id": m["instrument_id"],
                      "side": side, "z": round(z, 3), "entry_utc": et(day, 8, 35).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "exit_utc": et(day, 9, 30).strftime("%Y-%m-%dT%H:%M:%SZ"), "entry_px": m["entry_px"],
                      "exit_px": m["exit_px"], "gross_bps": round(gross * 1e4, 3), "cost_bps": round(2 * cs * 1e4, 3),
                      "net_bps": round((gross - 2 * cs) * 1e4, 3),
                      "random_net_bps": round((flip * side * gross - 2 * cs) * 1e4, 3),
                      "simulated": True, "broker_orders": False}
                self._append("trades.jsonl", tr)
                taken.append(tr)
        dec = {"type": "DAY", "date": day.isoformat(), "k": K, "rows": rows, "blocked": blocked,
               "signals": len(cands), "taken": [t["root"] for t in taken],
               "decided_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self._append("decisions.jsonl", dec)
        return dec

    def step(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or datetime.now(UTC)
        out: Dict[str, Any] = {"status": "IDLE", "actions": []}
        if not getattr(self.client, "configured", lambda: True)():
            self._beat("NO_API_KEY", "set DATABENTO_API_KEY in /etc/trader/trader.env", now)
            out["status"] = "NO_API_KEY"
            return out
        st = self._state()
        today = now.astimezone(NY_TZ).date()
        start = date.fromisoformat(st["started"])
        todo = [today - timedelta(days=i) for i in range(CATCH_UP_DAYS, -1, -1)]
        todo = [d for d in todo if d >= start and is_weekday(d) and d.isoformat() not in st["done_days"]]
        avail = None
        for d in todo:
            ready_at = et(d, 9, 31)
            if now < ready_at + timedelta(minutes=2):
                out["status"] = "WAITING"
                self._beat("WAITING", f"{d} evaluates after 09:33 ET", now)
                break
            if avail is None:
                avail = self.client.available_end()
            if avail is None or avail < ready_at:
                out["status"] = "WAITING_DATA"
                self._beat("WAITING_DATA", f"{d}: Databento historical data reaches {avail}", now)
                break
            try:
                dec = self.evaluate_day(st, d)
            except Exception as exc:
                self._error(f"{d}: {type(exc).__name__}: {exc}")
                self._beat("ERROR", f"{d}: {type(exc).__name__}", now)
                self._save(st)
                out["status"] = "ERROR"
                return out
            st["done_days"] = sorted(set(st["done_days"]) | {d.isoformat()})[-400:]
            out["actions"].append(f"{d}: {dec['signals']} signals, {len(dec['taken'])} trades")
        self._save(st)
        self.write_summary()
        if out["status"] == "IDLE":
            self._beat("IDLE", f"next: {self._next_day(today, now)} 09:33 ET", now)
        return out

    @staticmethod
    def _next_day(today: date, now: datetime) -> str:
        d = today if now < et(today, 9, 33) and is_weekday(today) else today + timedelta(days=1)
        while not is_weekday(d):
            d += timedelta(days=1)
        return d.isoformat()

    def write_summary(self) -> Dict[str, Any]:
        p = self.dir / "trades.jsonl"
        trades = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []
        st = read_json(self.dir / "state.json") or {}
        n = len(trades)
        by_day: Dict[str, Dict[str, float]] = {}
        for t in trades:
            dd = by_day.setdefault(t["date"], {"net_bps": 0.0, "random_net_bps": 0.0, "trades": 0})
            dd["net_bps"] += t["net_bps"]
            dd["random_net_bps"] += t["random_net_bps"]
            dd["trades"] += 1
        doc = {"strategy_id": STRATEGY_ID, "k": K, "roots": list(ROOTS), "trades": n,
               "days_evaluated": len(st.get("done_days") or []), "started": st.get("started"),
               "net_bps_sum": sum(t["net_bps"] for t in trades),
               "net_bps_avg": (sum(t["net_bps"] for t in trades) / n) if n else None,
               "gross_bps_sum": sum(t["gross_bps"] for t in trades),
               "random_net_bps_sum": sum(t["random_net_bps"] for t in trades),
               "win_rate": (sum(1 for t in trades if t["net_bps"] > 0) / n) if n else None,
               "by_day": by_day, "spend_usd": st.get("spend") or {}, "blocked": self._blocked(),
               "updated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "simulated": True, "broker_orders": False}
        write_json_atomic(self.dir / "summary.json", doc)
        return doc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_shadow.futures_macro", description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args(argv)
    eng = FuturesMacro(log=lambda s: print(s, flush=True))
    if a.loop:
        while True:
            try:
                s = eng.step()
                if s.get("actions"):
                    print(json.dumps(s), flush=True)
            except Exception as exc:
                print(f"[futures_macro] step failed: {type(exc).__name__}", flush=True)
                eng._error(f"step: {type(exc).__name__}: {exc}")
            time.sleep(60)
    print(json.dumps(eng.step(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
