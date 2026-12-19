"""Nifty / Bank Nifty F&O data recorder (owner, 19 Dec 2026). Collects what Kite has no history of, for later
research (footprint-style order flow, volume, gamma exposure). Data only: no trading, no orders.

    python -m ml_shadow.india_recorder --loop        # systemd: trader-india-recorder
    python -m ml_shadow.india_recorder --once

During the NSE session (09:15-15:30 IST, weekdays) with the day's Zerodha login:
* every 5 minutes, one snapshot of the option chain: NIFTY and BANKNIFTY, the two nearest expiries, strikes within
  +-STRIKE_BAND of the 09:15 spot, plus the current and next futures and both indices (Kite /quote: last price,
  volume, OI, total buy / sell quantity, best 5 bid / ask levels). About 500 instruments, 2 requests.
After 15:40 IST: 1-minute candles with OI of the current and next futures and 1-minute index candles for the day
(Kite keeps minute history of live contracts, so a day without a login is caught up within CATCH_UP_DAYS; the
option chain snapshots of such a day are lost, Kite has no history of them).

Files: ``<ml_dir>/india_rec/<YYYY-MM-DD>/chain.jsonl.gz`` (one JSON line per snapshot, gzip members appended),
``fut_1m.json.gz``, ``spot_1m.json.gz``, and ``heartbeat.json`` / ``summary.json`` / ``errors.log`` in
``india_rec/``. Market data stays on the VPS: never in git, never redistributed.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .config import get_ml_dir, read_json, write_json_atomic

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))
DIR = "india_rec"
NAMES = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK"}      # NFO name -> NSE index tradingsymbol
STRIKE_BAND = 0.06
EXPIRIES = 2
SNAP_MIN = 5
OPEN, CLOSE, EOD = (9, 15), (15, 30), (15, 40)
CATCH_UP_DAYS = 5
MAX_PER_QUOTE = 500


def ist(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST).astimezone(UTC)


class KiteClient:
    """Read-only wrapper over kite.py (every call goes through its ALLOWED list)."""

    def __init__(self) -> None:
        import kite as K
        self.K = K

    def status(self) -> str:
        if not self.K.configured():
            return "NO_KITE"
        return "OK" if self.K.connected() else "NO_SESSION"

    def nfo(self) -> List[Dict[str, str]]:
        return self.K.instruments("NFO")

    def nse(self) -> List[Dict[str, str]]:
        return self.K.instruments("NSE")

    def quote(self, names: Sequence[str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for i in range(0, len(names), MAX_PER_QUOTE):
            out.update(self.K._call("GET", "/quote", params={"i": list(names[i:i + MAX_PER_QUOTE])}) or {})
        return out

    def minute(self, token: int, start: datetime, end: datetime, oi: bool) -> List[list]:
        fmt = "%Y-%m-%d %H:%M:%S"
        d = self.K._call("GET", "/instruments/historical/%d/minute" % int(token),
                         params={"from": start.astimezone(IST).strftime(fmt), "to": end.astimezone(IST).strftime(fmt),
                                 "oi": int(oi)})
        return (d or {}).get("candles") or []


def pick_universe(nfo: List[Dict[str, str]], nse: List[Dict[str, str]], spot: Dict[str, float], today: date
                  ) -> Dict[str, Any]:
    """Instruments to snapshot today: per underlying the next EXPIRIES option expiries (strikes within the band
    around spot), the current and next futures, and the index."""
    uni: Dict[str, Any] = {"options": [], "futures": [], "indices": []}
    for name, idx in NAMES.items():
        row = next((r for r in nse if r["tradingsymbol"] == idx), None)
        if row:
            uni["indices"].append({"name": name, "kite": f"NSE:{idx}", "token": int(row["instrument_token"])})
        mine = [r for r in nfo if r.get("name") == name and (r.get("expiry") or "") >= today.isoformat()]
        futs = sorted((r for r in mine if r["instrument_type"] == "FUT"), key=lambda r: r["expiry"])[:2]
        uni["futures"] += [{"name": name, "kite": f"NFO:{r['tradingsymbol']}", "token": int(r["instrument_token"]),
                            "expiry": r["expiry"]} for r in futs]
        s = spot.get(name)
        exps = sorted({r["expiry"] for r in mine if r["instrument_type"] in ("CE", "PE")})[:EXPIRIES]
        for r in mine:
            if r["instrument_type"] in ("CE", "PE") and r["expiry"] in exps and s:
                k = float(r["strike"] or 0)
                if abs(k / s - 1) <= STRIKE_BAND:
                    uni["options"].append({"name": name, "kite": f"NFO:{r['tradingsymbol']}", "expiry": r["expiry"],
                                           "strike": k, "type": r["instrument_type"]})
    return uni


def compact(kite_name: str, q: Dict[str, Any]) -> Dict[str, Any]:
    dep = q.get("depth") or {}
    lv = lambda side: [[x.get("price"), x.get("quantity"), x.get("orders")] for x in (dep.get(side) or [])[:5]]  # noqa: E731
    return {"k": kite_name, "ltp": q.get("last_price"), "ltq": q.get("last_quantity"), "ltt": q.get("last_trade_time"),
            "vol": q.get("volume"), "oi": q.get("oi"), "atp": q.get("average_price"),
            "bq": q.get("buy_quantity"), "sq": q.get("sell_quantity"), "bid": lv("buy"), "ask": lv("sell"),
            "ohlc": q.get("ohlc")}


class Recorder:
    def __init__(self, ml_dir: Optional[Path] = None, client=None,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        self.dir = self.ml_dir / DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.client = client or KiteClient()
        self.now = now_fn

    # ---------------------------------------------------------------------------------------- helpers
    def _day_dir(self, d: date) -> Path:
        p = self.dir / d.isoformat()
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _state(self) -> Dict[str, Any]:
        st = read_json(self.dir / "state.json") or {}
        st.setdefault("eod_done", [])
        st.setdefault("snapshots", {})
        st.setdefault("started", self.now().astimezone(IST).date().isoformat())
        return st

    def _error(self, msg: str) -> None:
        try:
            with open(self.dir / "errors.log", "a", encoding="utf-8") as fh:
                fh.write(f"{self.now().isoformat()} {msg}\n")
        except OSError:
            pass

    def _beat(self, status: str, detail: str) -> None:
        write_json_atomic(self.dir / "heartbeat.json", {"utc": self.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                         "status": status, "detail": detail})

    def _universe(self, d: date, st: Dict[str, Any]) -> Dict[str, Any]:
        path = self._day_dir(d) / "universe.json"
        uni = read_json(path)
        if uni:
            return uni
        nse = self.client.nse()
        names = [f"NSE:{v}" for v in NAMES.values()]
        q = self.client.quote(names)
        spot = {n: (q.get(f"NSE:{i}") or {}).get("last_price") for n, i in NAMES.items()}
        uni = pick_universe(self.client.nfo(), nse, spot, d)
        uni["spot_at_pick"] = spot
        write_json_atomic(path, uni)
        return uni

    # ---------------------------------------------------------------------------------------- jobs
    def snapshot(self, d: date, st: Dict[str, Any]) -> int:
        uni = self._universe(d, st)
        names = [x["kite"] for x in uni["indices"] + uni["futures"] + uni["options"]]
        q = self.client.quote(names)
        rows = [compact(n, q[n]) for n in names if n in q]
        line = json.dumps({"utc": self.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "n": len(rows), "rows": rows},
                          separators=(",", ":"))
        with gzip.open(self._day_dir(d) / "chain.jsonl.gz", "at", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return len(rows)

    def eod(self, d: date) -> Dict[str, int]:
        uni = self._universe(d, {})
        start, end = ist(d, 9, 15), ist(d, 15, 30)
        fut = {x["kite"]: self.client.minute(x["token"], start, end, True) for x in uni["futures"]}
        spot = {x["kite"]: self.client.minute(x["token"], start, end, False) for x in uni["indices"]}
        dd = self._day_dir(d)
        for name, doc in (("fut_1m.json.gz", fut), ("spot_1m.json.gz", spot)):
            with gzip.open(dd / name, "wt", encoding="utf-8") as fh:
                json.dump(doc, fh, separators=(",", ":"))
        return {k: len(v) for k, v in {**fut, **spot}.items()}

    def step(self) -> Dict[str, Any]:
        now = self.now()
        loc = now.astimezone(IST)
        today = loc.date()
        st = self._state()
        out: Dict[str, Any] = {"status": "IDLE", "actions": []}
        ks = self.client.status()
        in_session = today.weekday() < 5 and ist(today, *OPEN) <= now <= ist(today, *CLOSE)
        if ks != "OK":
            if in_session or self._eod_pending(today, now, st):
                write_json_atomic(self.dir / "state.json", st)
                out["status"] = ks
                self._beat(ks, "connect Zerodha on the dashboard (Kite session expires ~06:00 IST daily)"
                           if ks == "NO_SESSION" else "KITE_API_KEY / KITE_API_SECRET not set")
                return out
        if in_session:
            slot = f"{loc.hour:02d}{loc.minute // SNAP_MIN * SNAP_MIN:02d}"
            done = st["snapshots"].get(today.isoformat(), [])
            if slot not in done:
                try:
                    n = self.snapshot(today, st)
                    done.append(slot)
                    st["snapshots"] = {today.isoformat(): done}
                    out["actions"].append(f"snapshot {slot}: {n} instruments")
                except Exception as exc:
                    self._error(f"snapshot {today} {slot}: {type(exc).__name__}: {exc}")
                    out["status"] = "ERROR"
            out["status"] = out["status"] if out["status"] == "ERROR" else "RECORDING"
        for d in self._eod_days(today, now, st):
            try:
                n = self.eod(d)
                st["eod_done"] = sorted(set(st["eod_done"]) | {d.isoformat()})[-60:]
                out["actions"].append(f"eod {d}: {n}")
            except Exception as exc:
                self._error(f"eod {d}: {type(exc).__name__}: {exc}")
                out["status"] = "ERROR"
                break
        write_json_atomic(self.dir / "state.json", st)
        self._summary(today, st)
        snaps = len(st["snapshots"].get(today.isoformat(), []))
        self._beat(out["status"], f"{today}: {snaps} snapshots" + (" (session closed)" if not in_session else ""))
        return out

    def _eod_days(self, today: date, now: datetime, st: Dict[str, Any]) -> List[date]:
        days = []
        for i in range(CATCH_UP_DAYS, -1, -1):
            d = today - timedelta(days=i)
            if d.weekday() >= 5 or d.isoformat() in st["eod_done"]:
                continue
            if d == today and now < ist(today, *EOD):
                continue
            if d.isoformat() < st["started"]:
                continue                 # nothing before the recorder started
            days.append(d)
        return days

    def _eod_pending(self, today: date, now: datetime, st: Dict[str, Any]) -> bool:
        return bool(self._eod_days(today, now, st))

    def _summary(self, today: date, st: Dict[str, Any]) -> None:
        days = sorted(p.name for p in self.dir.iterdir() if p.is_dir())
        size = sum(f.stat().st_size for p in self.dir.iterdir() if p.is_dir() for f in p.iterdir())
        write_json_atomic(self.dir / "summary.json", {
            "days_recorded": len(days), "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
            "snapshots_today": len(st["snapshots"].get(today.isoformat(), [])), "eod_done": st["eod_done"][-10:],
            "disk_mb": round(size / 1e6, 2), "updated_utc": self.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data_only": True, "broker_orders": False})


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_shadow.india_recorder", description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args(argv)
    rec = Recorder()
    if a.loop:
        while True:
            try:
                s = rec.step()
                if s.get("actions"):
                    print(json.dumps(s), flush=True)
            except Exception as exc:
                print(f"[india_recorder] step failed: {type(exc).__name__}", flush=True)
                rec._error(f"step: {type(exc).__name__}: {exc}")
            time.sleep(20)
    print(json.dumps(rec.step(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
