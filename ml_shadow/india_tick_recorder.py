"""Nifty / Bank Nifty futures tick recorder (owner, 20 Dec 2026): every Kite WebSocket tick in full mode for the order-
flow / footprint research to come. Data only: the WebSocket only streams prices; nothing here can place an order.

    python -m ml_shadow.india_tick_recorder        # systemd: trader-india-ticks

Instruments, picked each trading day: the current and next NIFTY and BANKNIFTY futures, the NIFTY 50 and NIFTY BANK
indices and INDIA VIX. Every tick between 09:00 and 15:35 IST is appended (gzip members every ~10 s) to
``<ml_dir>/india_ticks/<YYYY-MM-DD>/ticks.jsonl.gz`` with: receive time, exchange time, last trade time, last price,
last quantity, average price, cumulative volume, total buy / sell quantity, OI and the 5-level depth (price,
quantity, orders) on both sides. For the dashboard's order-book heatmap it also keeps, per futures contract and
minute, the average resting bid / ask quantity per price bin and the traded volume split by the tick rule
(``heat.json`` next to the ticks; rebuilt from the tick file after a restart). Needs the day's Zerodha login (India ORB tab); without it the status is NO_SESSION.
Market data stays on the VPS: never in git, never redistributed.
"""
from __future__ import annotations

import gzip
import json
import os
import struct
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import india_absorption as absorption
from .config import get_ml_dir, write_json_atomic

IST = timezone(timedelta(hours=5, minutes=30))
DIR = "india_ticks"
NAMES = ("NIFTY", "BANKNIFTY")
INDICES = ("NIFTY 50", "NIFTY BANK", "INDIA VIX")
START, STOP = (9, 0), (15, 35)
FLUSH_S = 10
WS = "wss://ws.kite.trade?api_key=%s&access_token=%s"


def _div(token: int) -> float:
    seg = token & 0xFF
    return 10000000.0 if seg == 3 else 10000.0 if seg == 6 else 100.0


def parse_full(buf: bytes) -> List[Dict[str, Any]]:
    """Kite binary message -> compact tick dicts. Full-mode packets (184 bytes) keep depth; index packets keep
    ltp / OHLC; heartbeats (1 byte) -> []."""
    if len(buf) < 2:
        return []
    n = struct.unpack(">H", buf[:2])[0]
    out, j = [], 2
    for _ in range(n):
        if j + 2 > len(buf):
            break
        ln = struct.unpack(">H", buf[j:j + 2])[0]
        p = buf[j + 2:j + 2 + ln]
        j += 2 + ln
        if len(p) < 8:
            continue
        tok = struct.unpack(">I", p[:4])[0]
        d = _div(tok)
        t: Dict[str, Any] = {"tok": tok, "ltp": struct.unpack(">i", p[4:8])[0] / d}
        if len(p) in (28, 32):
            v = struct.unpack(">iiiiii", p[4:28])
            t.update(h=v[1] / d, l=v[2] / d, o=v[3] / d, c=v[4] / d)
            if len(p) == 32:
                t["xt"] = struct.unpack(">I", p[28:32])[0]
        elif len(p) >= 64:
            v = struct.unpack(">iiiIIIiiiiI", p[4:48])
            t.update(ltq=v[1], atp=v[2] / d, vol=v[3], bq=v[4], sq=v[5], o=v[6] / d, h=v[7] / d, l=v[8] / d,
                     c=v[9] / d, ltt=v[10])
            oi, oih, oil, xt = struct.unpack(">IIII", p[48:64])
            t.update(oi=oi, xt=xt)
            if len(p) >= 184:
                lv = [struct.unpack(">IiH", p[64 + 12 * k:74 + 12 * k]) for k in range(10)]
                t["bid"] = [[x[1] / d, x[0], x[2]] for x in lv[:5]]
                t["ask"] = [[x[1] / d, x[0], x[2]] for x in lv[5:]]
        out.append(t)
    return out


def pick(nfo: List[Dict[str, str]], nse: List[Dict[str, str]], today: date) -> Dict[int, str]:
    """token -> label for the day's instruments."""
    out: Dict[int, str] = {}
    for name in NAMES:
        futs = sorted((r for r in nfo if r.get("name") == name and r.get("instrument_type") == "FUT"
                       and (r.get("expiry") or "") >= today.isoformat()), key=lambda r: r["expiry"])[:2]
        for r in futs:
            out[int(r["instrument_token"])] = "NFO:" + r["tradingsymbol"]
    for r in nse:
        if r.get("tradingsymbol") in INDICES:
            out[int(r["instrument_token"])] = "NSE:" + r["tradingsymbol"]
    return out


HEAT_BIN = {"NIFTY": 0.5, "BANKNIFTY": 1.0}
HEAT_FILE = "heat.json"
ABS_FILE = "absorption.json"


def _bin_for(label: str) -> Optional[float]:
    if not label.startswith("NFO:"):
        return None
    sym = label[4:]
    return HEAT_BIN["BANKNIFTY"] if sym.startswith("BANKNIFTY") else HEAT_BIN["NIFTY"] if sym.startswith("NIFTY") else None


class HeatAgg:
    """Per futures contract and IST minute: average resting bid / ask quantity per price bin (5-level depth),
    traded volume per price bin split by the tick rule (up-tick = buy, down-tick = sell), and the last price."""

    def __init__(self) -> None:
        self.data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.prev: Dict[str, Dict[str, float]] = {}

    def add(self, t: Dict[str, Any]) -> None:
        lab = t.get("k", "")
        b = _bin_for(lab)
        if b is None or "rt" not in t:
            return
        m = datetime.fromtimestamp(t["rt"], IST).strftime("%H:%M")
        cell = self.data.setdefault(lab, {}).setdefault(m, {"n": 0, "bid": {}, "ask": {}, "buy": {}, "sell": {}})
        key = lambda px: f"{round(px / b) * b:.2f}"  # noqa: E731
        if t.get("bid") or t.get("ask"):
            cell["n"] += 1
            for side in ("bid", "ask"):
                for px, q, _o in t.get(side) or []:
                    if px and q:
                        k = key(px)
                        cell[side][k] = cell[side].get(k, 0) + q
        ltp, vol = t.get("ltp"), t.get("vol")
        if ltp:
            cell["ltp"] = ltp
            pv = self.prev.get(lab)
            if pv and vol is not None and vol > pv["vol"]:
                dv = vol - pv["vol"]
                side = "buy" if ltp > pv["ltp"] else "sell" if ltp < pv["ltp"] else pv.get("side", "buy")
                k = key(ltp)
                cell[side][k] = cell[side].get(k, 0) + dv
                self.prev[lab] = {"ltp": ltp, "vol": vol, "side": side}
            elif vol is not None:
                self.prev[lab] = {"ltp": ltp, "vol": vol, "side": (pv or {}).get("side", "buy")}

    def snapshot(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for lab, mins in self.data.items():
            rows = {}
            for m, c in sorted(mins.items()):
                n = max(c["n"], 1)
                rows[m] = {"bid": {k: round(v / n) for k, v in c["bid"].items()},
                           "ask": {k: round(v / n) for k, v in c["ask"].items()},
                           "buy": c["buy"], "sell": c["sell"], "ltp": c.get("ltp")}
            out[lab] = {"bin": _bin_for(lab), "minutes": rows}
        return out


class TickRecorder:
    def __init__(self, ml_dir: Optional[Path] = None, now_fn: Callable[[], float] = time.time) -> None:
        self.dir = get_ml_dir(ml_dir) / DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.now = now_fn
        self.lock = threading.Lock()
        self.buf: List[str] = []
        self.labels: Dict[int, str] = {}
        self.day: Optional[date] = None
        self.counts: Dict[str, int] = {}
        self.status, self.detail = "STARTING", ""
        self.last_flush = self.now()
        self.heat = HeatAgg()

    def ist_now(self) -> datetime:
        return datetime.fromtimestamp(self.now(), IST)

    def in_window(self) -> bool:
        t = self.ist_now()
        return t.weekday() < 5 and START <= (t.hour, t.minute) < STOP

    def on_ticks(self, ticks: List[Dict[str, Any]]) -> None:
        if not self.in_window():
            return
        rt = round(self.now(), 3)
        with self.lock:
            for t in ticks:
                lab = self.labels.get(t["tok"])
                if lab is None:
                    continue
                t["k"] = lab
                t["rt"] = rt
                self.buf.append(json.dumps(t, separators=(",", ":")))
                self.heat.add(t)
                self.counts[lab] = self.counts.get(lab, 0) + 1

    def flush(self, force: bool = False) -> int:
        if not force and self.now() - self.last_flush < FLUSH_S:
            return 0
        with self.lock:
            lines, self.buf = self.buf, []
        self.last_flush = self.now()
        if not lines:
            return 0
        d = self.ist_now().date()
        p = self.dir / d.isoformat()
        p.mkdir(parents=True, exist_ok=True)
        with gzip.open(p / "ticks.jsonl.gz", "at", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        with self.lock:
            snap = self.heat.snapshot()
        write_json_atomic(p / HEAT_FILE, snap)
        try:
            write_json_atomic(p / ABS_FILE, absorption.detect_all(snap, self.prev_heat(d)))
        except Exception as e:  # noqa: BLE001  (data only: never let the detector stop the recording)
            self.detail = f"absorption detector error: {e}"
        return len(lines)

    def new_day_if_needed(self, nfo_fn, nse_fn) -> bool:
        today = self.ist_now().date()
        if self.day == today and self.labels:
            return False
        self.labels = pick(nfo_fn(), nse_fn(), today)
        self.day = today
        self.counts = {}
        self.heat = HeatAgg()
        self.rebuild_heat(today)
        (self.dir / today.isoformat()).mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.dir / today.isoformat() / "instruments.json",
                          {str(k): v for k, v in self.labels.items()})
        return True

    def prev_heat(self, d: date) -> Dict[str, Any]:
        """heat.json of the latest recorded session before d (for volume-profile HVNs); cached per day."""
        if getattr(self, "_prev_for", None) != d:
            days = sorted(x.name for x in self.dir.iterdir()
                          if x.is_dir() and x.name < d.isoformat() and (x / HEAT_FILE).exists())
            try:
                self._prev = json.loads((self.dir / days[-1] / HEAT_FILE).read_text(encoding="utf-8")) if days else {}
            except (OSError, ValueError):
                self._prev = {}
            self._prev_for = d
        return self._prev

    def rebuild_heat(self, d: date) -> int:
        """After a restart mid-day, rebuild the heatmap aggregation from the day's tick file."""
        f = self.dir / d.isoformat() / "ticks.jsonl.gz"
        n = 0
        if not f.exists():
            return 0
        try:
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        t = json.loads(line)
                    except ValueError:
                        continue
                    self.heat.add(t)
                    lab = t.get("k")
                    if lab:
                        self.counts[lab] = self.counts.get(lab, 0) + 1
                    n += 1
        except (OSError, EOFError):
            pass
        return n

    def beat(self) -> None:
        days = sorted(p.name for p in self.dir.iterdir() if p.is_dir())
        size = sum(f.stat().st_size for p in self.dir.iterdir() if p.is_dir() for f in p.iterdir())
        ts = datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_json_atomic(self.dir / "heartbeat.json", {"utc": ts, "status": self.status, "detail": self.detail})
        write_json_atomic(self.dir / "summary.json", {
            "days_recorded": len(days), "last_day": days[-1] if days else None,
            "ticks_today": sum(self.counts.values()), "by_instrument": dict(self.counts),
            "disk_mb": round(size / 1e6, 2), "updated_utc": ts, "data_only": True, "broker_orders": False})


def run() -> None:  # pragma: no cover - needs the network and a Kite session
    import kite as K
    import websocket
    rec = TickRecorder()
    state: Dict[str, Any] = {"ws": None}

    def subscribe(ws):
        toks = sorted(rec.labels)
        ws.send(json.dumps({"a": "subscribe", "v": toks}))
        ws.send(json.dumps({"a": "mode", "v": ["full", toks]}))
        print(f"[ticks] subscribed {len(toks)}: {sorted(rec.labels.values())}", flush=True)

    def on_open(ws):
        subscribe(ws)

    def on_message(ws, msg):
        if isinstance(msg, (bytes, bytearray)):
            rec.on_ticks(parse_full(bytes(msg)))

    def on_error(ws, err):
        print(f"[ticks] stream error: {err}", flush=True)

    def housekeeping():
        while True:
            time.sleep(2)
            try:
                rec.flush()
                if rec.in_window():
                    if state["ws"] is not None and rec.new_day_if_needed(lambda: K.instruments("NFO"),
                                                                        lambda: K.instruments("NSE")):
                        subscribe(state["ws"])
                    rec.status = "RECORDING" if state["ws"] is not None else rec.status
                    rec.detail = f"{sum(rec.counts.values())} ticks today"
                else:
                    rec.flush(force=True)
                    if state["ws"] is not None:
                        state["ws"].close()          # stop streaming outside the session window
                    if rec.status == "RECORDING":
                        rec.status, rec.detail = "CLOSED", f"{sum(rec.counts.values())} ticks today"
                rec.beat()
            except Exception as exc:
                print(f"[ticks] housekeeping: {type(exc).__name__}: {exc}", flush=True)

    threading.Thread(target=housekeeping, daemon=True).start()
    while True:
        if not rec.in_window():
            if rec.status not in ("CLOSED", "IDLE"):
                rec.status, rec.detail = "IDLE", "outside 09:00-15:35 IST"
            time.sleep(20)
            continue
        s = K.load_session()
        k, _ = K.keys()
        if not (s and k):
            rec.status, rec.detail = "NO_SESSION", "connect Zerodha on the India ORB tab"
            time.sleep(30)
            continue
        try:
            rec.new_day_if_needed(lambda: K.instruments("NFO"), lambda: K.instruments("NSE"))
        except Exception as exc:
            rec.status, rec.detail = "ERROR", f"instruments: {type(exc).__name__}"
            time.sleep(30)
            continue
        state["ws"] = websocket.WebSocketApp(WS % (k, s["access_token"]), on_open=on_open, on_message=on_message,
                                             on_error=on_error)
        rec.status, rec.detail = "RECORDING", "connected"
        state["ws"].run_forever(ping_interval=20, ping_timeout=10)
        state["ws"] = None
        rec.flush(force=True)
        time.sleep(5)


if __name__ == "__main__":  # pragma: no cover
    os.chdir(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
    print("[ticks] India futures tick recorder starting (data only, no orders)", flush=True)
    run()
