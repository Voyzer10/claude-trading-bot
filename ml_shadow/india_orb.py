"""Nifty 50 / Bank Nifty opening-range-breakout forward paper test (owner, 18 Dec 2026). Simulated only: no broker,
no orders.

    python -m ml_shadow.india_orb --loop        # systemd: trader-ml-india
    python -m ml_shadow.india_orb --once

The rule is the pre-registered ``orb`` strategy of ``ml_data/research/india_index_v1.py`` (dev FAIL: t -0.84 < 2.5,
gross +4.8 bp/trade below the ~7.3 bp cost; this is a forward test, not a strategy), frozen:

* NIFTY 50 and NIFTY BANK index 5-minute bars (Kite historical API; spot stands in for the futures).
* Opening range = high / low of the 09:15, 09:20 and 09:25 bars (H, L, width W). The first bar from 09:30 to 11:55
  whose close is above H + K*W goes long, below L - K*W short; enter at the next bar's open, exit at the open of the
  15:20 bar. K = 0.25 (what the walk-forward picks from the last dev year, 2023). One trade per index a day.
* Cost = today's NSE index-futures round trip (STT 0.05% sell, exchange 0.00173%/side, SEBI, stamp 0.002% buy,
  Rs 20/order brokerage, GST 18%, 0.5 bp slippage/side) on one lot (NIFTY 65, BANKNIFTY 30).
* Daily P&L = sum of net trade returns / 2. A coin-flip side on the same trades is the baseline.

A day is evaluated after 15:30 IST from the day's candles, exactly as in the backtest (a session needs >= 70 of the
75 bars; holidays have none). Kite's day session comes from the dashboard's Zerodha login (expires ~06:00 IST each
day); without it the bot waits as NO_SESSION and catches up on the last 5 days once logged in. Files:
``<ml_dir>/india_orb/``. The global ML kill switch / pause and ``control.json`` {"enabled": false} stop new trades.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .config import get_ml_dir, read_json, write_json_atomic

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))
LEDGER_DIR = "india_orb"
STRATEGY_ID = "india_orb_v1"
SYMBOLS = {"NIFTY": "NSE:NIFTY50", "BANKNIFTY": "NSE:BANKNIFTY"}
K = 0.25
SLOTS, MIN_SLOTS, OR_SLOTS, LAST_SIGNAL, EXIT_SLOT = 75, 70, 3, 32, 73
CATCH_UP_DAYS = 5
READY = (15, 30)

LOT = {"NIFTY": 65, "BANKNIFTY": 30}
STT_SELL, EXCH, SEBI, STAMP_BUY, BROKERAGE_RS, GST, SLIP_SIDE = 0.0005, 0.0000173, 1e-6, 0.00002, 20.0, 0.18, 0.00005

Candle = Tuple[datetime, float, float, float, float]       # (utc start, o, h, l, c)
Fetcher = Callable[[str, datetime, datetime], List[Candle]]


def round_trip_cost(sym: str, price: float) -> float:
    notional = price * LOT[sym]
    brok = 2 * BROKERAGE_RS / notional
    return STT_SELL + STAMP_BUY + brok + 2 * EXCH + 2 * SEBI + GST * (brok + 2 * EXCH + 2 * SEBI) + 2 * SLIP_SIDE


def ist(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST).astimezone(UTC)


def slot_of(t: datetime) -> Optional[int]:
    loc = t.astimezone(IST)
    m = (loc.hour - 9) * 60 + loc.minute - 15
    if m < 0 or m % 5 or loc.second:
        return None
    s = m // 5
    return s if s < SLOTS else None


def day_grid(candles: Sequence[Candle], day: date) -> Dict[int, Tuple[float, float, float, float]]:
    g: Dict[int, Tuple[float, float, float, float]] = {}
    for t, o, h, l, c in candles:
        if t.astimezone(IST).date() != day:
            continue
        s = slot_of(t)
        if s is not None and s not in g:
            g[s] = (o, h, l, c)
    return g


def orb_signal(g: Dict[int, Tuple[float, float, float, float]], k: float = K) -> Dict[str, Any]:
    """Same rule as research ``orb_candidates`` for one symbol-day."""
    if len(g) < MIN_SLOTS:
        return {"ok": False, "reason": "NOT_A_SESSION" if g else "HOLIDAY"}
    rng = [g[s] for s in range(OR_SLOTS) if s in g]
    if not rng:
        return {"ok": False, "reason": "NO_OPENING_RANGE"}
    H, L = max(r[1] for r in rng), min(r[2] for r in rng)
    W = H - L
    out: Dict[str, Any] = {"ok": True, "H": H, "L": L, "W": W, "signal": None}
    if not W > 0:
        out["reason"] = "ZERO_RANGE"
        return out
    for j in range(OR_SLOTS, LAST_SIGNAL + 1):
        if j not in g:
            continue
        c = g[j][3]
        side = 1 if c > H + k * W else (-1 if c < L - k * W else 0)
        if side:
            if j + 1 not in g or EXIT_SLOT not in g:
                out["reason"] = "MISSING_BARS"
                return out
            out.update(signal={"side": side, "signal_slot": j, "entry_slot": j + 1, "entry_px": g[j + 1][0],
                               "exit_px": g[EXIT_SLOT][0], "signal_close": c})
            return out
    out["reason"] = "NO_BREAKOUT"
    return out


def slot_time(day: date, s: int) -> datetime:
    return ist(day, 9, 15) + timedelta(minutes=5 * s)


def coin_flip(trade_id: str) -> int:
    return 1 if int(hashlib.sha256(trade_id.encode()).hexdigest()[:8], 16) % 2 == 0 else -1


def kite_fetcher() -> Tuple[Fetcher, Callable[[], str]]:
    """Live fetcher from kite.py (read-only) and a status probe: OK / NO_KITE / NO_SESSION."""
    import kite as K_

    def fetch(key: str, start: datetime, end: datetime) -> List[Candle]:
        return [(t, o, h, l, c) for t, o, h, l, c, _v in K_.candles(key, start, end, interval="5minute")]

    def status() -> str:
        if not K_.configured():
            return "NO_KITE"
        return "OK" if K_.connected() else "NO_SESSION"

    return fetch, status


class IndiaOrb:
    def __init__(self, ml_dir: Optional[Path] = None, *, fetch: Optional[Fetcher] = None,
                 kite_status: Optional[Callable[[], str]] = None) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        self.dir = self.ml_dir / LEDGER_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        if fetch is None:
            fetch, kite_status = kite_fetcher()
        self.fetch = fetch
        self.kite_status = kite_status or (lambda: "OK")

    def _state(self) -> Dict[str, Any]:
        st = read_json(self.dir / "state.json") or {}
        st.setdefault("done_days", [])
        st.setdefault("started", datetime.now(IST).date().isoformat())
        return st

    def _append(self, name: str, row: Dict[str, Any]) -> None:
        with open(self.dir / name, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _error(self, msg: str) -> None:
        try:
            with open(self.dir / "errors.log", "a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now(UTC).isoformat()} {msg}\n")
        except OSError:
            pass

    def _beat(self, status: str, detail: str, now: datetime) -> None:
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

    def evaluate_day(self, day: date) -> Dict[str, Any]:
        blocked = self._blocked()
        rows, taken, sessions = [], [], 0
        for sym, key in SYMBOLS.items():
            g = day_grid(self.fetch(key, ist(day, 9, 15), ist(day, 15, 30)), day)
            sig = orb_signal(g)
            sessions += bool(sig.get("ok"))
            row = {"sym": sym, "bars": len(g), "ok": sig.get("ok"), "reason": sig.get("reason"),
                   "or_high": sig.get("H"), "or_low": sig.get("L")}
            s = sig.get("signal")
            if s:
                row.update(side=s["side"], signal_time=slot_time(day, s["signal_slot"]).strftime("%Y-%m-%dT%H:%M:%SZ"))
            rows.append(row)
            if s and not blocked:
                tid = f"{STRATEGY_ID}|{day.isoformat()}|{sym}"
                gross = s["side"] * (s["exit_px"] / s["entry_px"] - 1)
                cost = round_trip_cost(sym, s["entry_px"])
                flip = coin_flip(tid)
                tr = {"trade_id": tid, "date": day.isoformat(), "sym": sym, "side": s["side"], "k": K,
                      "or_high": sig["H"], "or_low": sig["L"],
                      "signal_utc": slot_time(day, s["signal_slot"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "entry_utc": slot_time(day, s["entry_slot"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "exit_utc": slot_time(day, EXIT_SLOT).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "entry_px": s["entry_px"], "exit_px": s["exit_px"], "gross_bps": round(gross * 1e4, 3),
                      "cost_bps": round(cost * 1e4, 3), "net_bps": round((gross - cost) * 1e4, 3),
                      "random_net_bps": round((flip * gross - cost) * 1e4, 3), "simulated": True,
                      "broker_orders": False}
                self._append("trades.jsonl", tr)
                taken.append(sym)
        dec = {"type": "DAY", "date": day.isoformat(), "k": K, "session": sessions > 0, "rows": rows,
               "blocked": blocked, "taken": taken, "decided_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self._append("decisions.jsonl", dec)
        return dec

    def step(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or datetime.now(UTC)
        out: Dict[str, Any] = {"status": "IDLE", "actions": []}
        st = self._state()
        today = now.astimezone(IST).date()
        start = date.fromisoformat(st["started"])
        todo = [today - timedelta(days=i) for i in range(CATCH_UP_DAYS, -1, -1)]
        todo = [d for d in todo if d >= start and d.weekday() < 5 and d.isoformat() not in st["done_days"]]
        for d in todo:
            if now < ist(d, *READY):
                out["status"] = "WAITING"
                self._beat("WAITING", f"{d} evaluates after {READY[0]}:{READY[1]:02d} IST", now)
                break
            ks = self.kite_status()
            if ks != "OK":
                out["status"] = ks
                self._beat(ks, "connect Zerodha on the dashboard (Kite session expires ~06:00 IST daily)"
                           if ks == "NO_SESSION" else "KITE_API_KEY / KITE_API_SECRET not set", now)
                break
            try:
                dec = self.evaluate_day(d)
            except Exception as exc:
                self._error(f"{d}: {type(exc).__name__}: {exc}")
                self._beat("ERROR", f"{d}: {type(exc).__name__}", now)
                out["status"] = "ERROR"
                break
            st["done_days"] = sorted(set(st["done_days"]) | {d.isoformat()})[-400:]
            out["actions"].append(f"{d}: session={dec['session']} trades={len(dec['taken'])}")
        write_json_atomic(self.dir / "state.json", st)
        self.write_summary()
        if out["status"] == "IDLE":
            self._beat("IDLE", f"next: {self._next_day(today, now)} after 15:30 IST", now)
        return out

    @staticmethod
    def _next_day(today: date, now: datetime) -> str:
        d = today if now < ist(today, *READY) and today.weekday() < 5 else today + timedelta(days=1)
        while d.weekday() >= 5:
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
        doc = {"strategy_id": STRATEGY_ID, "k": K, "symbols": list(SYMBOLS), "trades": n,
               "days_evaluated": len(st.get("done_days") or []), "started": st.get("started"),
               "net_bps_sum": sum(t["net_bps"] for t in trades),
               "net_bps_avg": (sum(t["net_bps"] for t in trades) / n) if n else None,
               "gross_bps_sum": sum(t["gross_bps"] for t in trades),
               "random_net_bps_sum": sum(t["random_net_bps"] for t in trades),
               "win_rate": (sum(1 for t in trades if t["net_bps"] > 0) / n) if n else None,
               "cost_bps_typical": round(round_trip_cost("NIFTY", 25000.0) * 1e4, 2),
               "by_day": by_day, "blocked": self._blocked(),
               "updated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "simulated": True,
               "broker_orders": False}
        write_json_atomic(self.dir / "summary.json", doc)
        return doc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_shadow.india_orb", description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args(argv)
    eng = IndiaOrb()
    if a.loop:
        while True:
            try:
                s = eng.step()
                if s.get("actions"):
                    print(json.dumps(s), flush=True)
            except Exception as exc:
                print(f"[india_orb] step failed: {type(exc).__name__}", flush=True)
                eng._error(f"step: {type(exc).__name__}: {exc}")
            time.sleep(60)
    print(json.dumps(eng.step(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
