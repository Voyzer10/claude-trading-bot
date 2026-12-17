"""Event-days h60 paper strategy (intraday v1.2, frozen): a forward paper test, separate from the main ML shadow.

    python -m ml_shadow.event_h60 --loop          # the trader-ml-event service
    python -m ml_shadow.event_h60 --once          # one step (manual check)

Pure Python (the VPS has no numpy/sklearn). Uses the frozen model ``ml_shadow/registry/event_h60_v1/model.json``
written by ``ml_data.research.us_intraday_v1_2_freeze``. Same rules as the offline research, on the delayed-SIP clock
(data clock = now - 16 minutes, Alpaca Basic):

* before the session: daily context per symbol (previous close on today's price basis, 20-day share volume,
  20-day volatility and momentum from adjusted daily bars; spread estimate and previous day's last hour from the
  previous 5 days of 5m bars);
* 10:00 ET: event names = |gap| >= 2% or volume so far >= 3x the day's median ``rel_vol``;
* at 10:00, 11:00, ..., 15:00 (data clock): score event names on closed bars only, take a trade when
  |prediction| >= margin x round-trip cost, at most K per side; entry = the next bar's open, exit = the close of the
  bar ending 60 minutes later (or the session's last bar). No overnight positions.
* every trade is charged its estimated per-stock cost; a coin-flip-side baseline is kept on the same trades.

Simulated only: nothing here can reach a broker (``alpaca._get`` only allows market-data GETs with a paper key).
The global ML kill switch / pause in ``ml_control.json`` stops new entries. Files: ``<ml_dir>/event_h60/``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .explain import tree_contributions
from .config import get_ml_dir, read_json, write_json_atomic
from .features_lite import NY_TZ, LiteUSCalendar

UTC = timezone.utc
MODEL_ID = "event_h60_v1"
REGISTRY_FILE = Path(__file__).resolve().parent / "registry" / MODEL_ID / "model.json"
DATA_DELAY_MIN = 16
BAR_MIN = 5
LEDGER_DIR = "event_h60"
NOTIONAL_PER_TRADE = 10_000.0
SYMBOLS_PER_REQUEST = 100

# Fetcher: (symbols, start_utc, end_utc, timeframe, adjustment) -> {symbol: [alpaca bar dicts]}
Fetcher = Callable[[Sequence[str], datetime, datetime, str, str], Dict[str, List[Dict[str, Any]]]]


# --------------------------------------------------------------------------------------------------------- scorer

class TreeEnsemble:
    """Pure-Python scorer for the JSON export of a HistGradientBoostingRegressor."""

    def __init__(self, doc: Mapping[str, Any]) -> None:
        if doc.get("type") != "hgb_regressor_trees":
            raise ValueError("unsupported model type")
        self.features: List[str] = list(doc["features"])
        self.baseline = float(doc["baseline"])
        self.trees = doc["trees"]

    def predict(self, feats: Mapping[str, Optional[float]]) -> float:
        row = [feats.get(f) for f in self.features]
        out = self.baseline
        for t in self.trees:
            i = 0
            leaf, fi, thr, ml, lf, rt = t["leaf"], t["feature"], t["threshold"], t["missing_left"], t["left"], t["right"]
            while not leaf[i]:
                x = row[fi[i]]
                if x is None or x != x:
                    i = lf[i] if ml[i] else rt[i]
                elif x <= thr[i]:
                    i = lf[i]
                else:
                    i = rt[i]
            out += t["value"][i]
        return out


def load_model(path: Path = REGISTRY_FILE) -> Dict[str, Any]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if doc.get("model_id") != MODEL_ID or not doc.get("paper_only"):
        raise ValueError("not the frozen paper-only event_h60 model")
    return doc


# ------------------------------------------------------------------------------------------------------- features

def _f(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def day_grid(bars: Sequence[Mapping[str, Any]], session_open_utc: datetime, n_slots: int) -> List[Optional[Dict[str, float]]]:
    """Regular-session bars of one symbol and day placed on the 5-minute grid (None where no bar printed)."""
    grid: List[Optional[Dict[str, float]]] = [None] * n_slots
    for b in bars:
        ts = _ts(b.get("t"))
        k = int((ts - session_open_utc).total_seconds() // 60) // BAR_MIN
        if 0 <= k < n_slots and (ts - session_open_utc).total_seconds() % (BAR_MIN * 60) == 0:
            grid[k] = {"open": _f(b.get("o")), "high": _f(b.get("h")), "low": _f(b.get("l")), "close": _f(b.get("c")),
                       "volume": _f(b.get("v")) or 0.0, "vwap": _f(b.get("vw")), "trade_count": _f(b.get("n")) or 0.0}
    return grid


def _ts(raw: Any) -> datetime:
    s = str(raw).replace("Z", "+00:00")
    return datetime.fromisoformat(s).astimezone(UTC)


def symbol_features(grid: Sequence[Optional[Mapping[str, float]]], t_min: int, ctx: Mapping[str, Any]) -> Optional[Dict[str, Optional[float]]]:
    """Features at decision time t_min (minutes after the open) from bars that closed by then (slots < t_min/5).
    Mirrors ml_data.pipeline.us_intraday_samples.samples_from_bars."""
    i = t_min // BAR_MIN - 1
    if i < 0 or i >= len(grid):
        return None
    cl: List[Optional[float]] = []
    last = None
    first_open = None
    cumv = cumpv = cumtc = 0.0
    nseen = 0
    hi = lo = None
    orh = orl = None
    for k in range(i + 1):
        b = grid[k]
        traded = b is not None and (b["volume"] or 0) > 0
        if b is not None and b["close"] is not None:
            last = b["close"]
        cl.append(last)
        if b is not None:
            if b["high"] is not None:
                hi = b["high"] if hi is None else max(hi, b["high"])
            if b["low"] is not None:
                lo = b["low"] if lo is None else min(lo, b["low"])
            if k * BAR_MIN < 30:
                if b["high"] is not None:
                    orh = b["high"] if orh is None else max(orh, b["high"])
                if b["low"] is not None:
                    orl = b["low"] if orl is None else min(orl, b["low"])
            v = b["volume"] or 0.0
            px = b["vwap"] if b["vwap"] is not None else b["close"]
            cumv += v
            cumpv += (px or 0.0) * v
            cumtc += b["trade_count"] or 0.0
        if traded:
            nseen += 1
            if first_open is None:
                first_open = b["open"]
    c = cl[i]
    if c is None or first_open is None:
        return None

    def back(n: int) -> Optional[float]:
        j = i - n
        return _div(c, cl[j]) - 1 if j >= 0 and cl[j] else None
    bi = grid[i]
    if bi is None or bi["high"] is None or bi["low"] is None:
        hi = lo = None              # pandas cummax/cummin keep NaN on a missing bar: same as the training samples
    vwap = _div(cumpv, cumv) if cumv > 0 else None
    width = (orh - orl) if orh is not None and orl is not None else None
    ret_open = c / first_open - 1
    pc, adv, dvol = _f(ctx.get("prev_close_adj")), _f(ctx.get("adv20")), _f(ctx.get("d_vol20"))
    v_i = (bi["volume"] or 0.0) if bi else 0.0
    tc_i = (bi["trade_count"] or 0.0) if bi else 0.0
    return {
        "tod_min": float(t_min),
        "gap": (first_open / pc - 1) if pc and pc > 0 else None,
        "ret_open": ret_open, "ret_5m": back(1), "ret_30m": back(6), "ret_60m": back(12),
        "dist_vwap": (c / vwap - 1) if vwap else None,
        "dist_hi": (c / hi - 1) if hi else None, "dist_lo": (c / lo - 1) if lo else None,
        "or_pos": ((c - orl) / width) if width and width > 0 else 0.5,
        "or_width": (width / first_open) if width is not None else None,
        "rel_vol": (cumv / adv) if adv and adv > 0 else None,
        "range_so_far": ((hi - lo) / first_open) if hi is not None and lo is not None else None,
        "last_bar_vol_ratio": (v_i / (cumv / max(nseen, 1))) if cumv > 0 else None,
        "d_vol20": dvol, "d_mom20": _f(ctx.get("d_mom20")),
        "ret_open_z": (ret_open / dvol) if dvol and dvol > 0 else None,
        "spread_est": _f(ctx.get("spread_est")),
        "close_vs_bar_vwap": (bi["close"] / bi["vwap"] - 1) if bi and bi["close"] and bi["vwap"] else None,
        "trade_count_ratio": (tc_i / (cumtc / max(nseen, 1))) if cumtc > 0 else None,
        "ret_since_prev_close": ((ret_open + 1) * first_open / pc - 1) if pc and pc > 0 else None,
        "prev_last_hour": _f(ctx.get("prev_last_hour")),
    }


def ar_spread(grid: Sequence[Optional[Mapping[str, float]]], cap: float = 0.005) -> Optional[float]:
    """Abdi-Ranaldo spread of one day's 5m bars (same as the offline day_stats)."""
    acc, n = 0.0, 0
    for k in range(len(grid) - 1):
        b, nb = grid[k], grid[k + 1]
        if not b or not nb or None in (b["close"], b["high"], b["low"], nb["high"], nb["low"]):
            continue
        if min(b["close"], b["high"], b["low"], nb["high"], nb["low"]) <= 0:
            continue
        lc = math.log(b["close"])
        eta = (math.log(b["high"]) + math.log(b["low"])) / 2
        eta_n = (math.log(nb["high"]) + math.log(nb["low"])) / 2
        acc += (lc - eta) * (lc - eta_n)
        n += 1
    if n == 0:
        return None
    s2 = 4 * acc / n
    return min(math.sqrt(max(s2, 0.0)), cap)


def last_hour(grid: Sequence[Optional[Mapping[str, float]]]) -> Optional[float]:
    cl, last = [], None
    for b in grid:
        if b is not None and b["close"] is not None:
            last = b["close"]
        cl.append(last)
    if len(cl) < 13 or not cl[-1] or not cl[-13]:
        return None
    return cl[-1] / cl[-13] - 1


def daily_context(adj_bars: Sequence[Mapping[str, Any]], raw_bars: Sequence[Mapping[str, Any]], today: date) -> Dict[str, Optional[float]]:
    """From daily bars strictly before `today`: previous adjusted close, 20-day mean share volume, 20-day std and sum
    of daily log returns (min 10 days), as in us_intraday_samples.daily_context."""
    adj = [(_ts(b["t"]).astimezone(NY_TZ).date(), _f(b.get("c"))) for b in adj_bars]
    adj = [(d, c) for d, c in adj if d < today and c is not None]
    if any(c <= 0 for _, c in adj):
        # Alpaca's "all" adjustment gives some names (e.g. IP, JTAI) zero or negative adjusted prices. Such a series
        # has no usable prices or log returns, so the symbol gets no daily context (gap/rel_vol features missing)
        # instead of crashing the whole day's context build.
        adj = []
    raw = [(_ts(b["t"]).astimezone(NY_TZ).date(), _f(b.get("v"))) for b in raw_bars]
    raw = [(d, v) for d, v in raw if d < today and v is not None]
    out: Dict[str, Optional[float]] = {"prev_close_adj": adj[-1][1] if adj else None, "adv20": None,
                                       "d_vol20": None, "d_mom20": None}
    vols = [v for _, v in raw[-20:]]
    if len(vols) >= 10:
        out["adv20"] = sum(vols) / len(vols)
    lr = [math.log(adj[j][1] / adj[j - 1][1]) for j in range(1, len(adj))][-20:]
    if len(lr) >= 10:
        m = sum(lr) / len(lr)
        out["d_vol20"] = math.sqrt(sum((x - m) ** 2 for x in lr) / (len(lr) - 1))
        out["d_mom20"] = sum(lr)
    return out


def cost_per_side(spread: Optional[float], cfg: Mapping[str, Any]) -> float:
    if spread is None:
        return cfg["default_bps"] / 1e4
    return max(cfg["floor_bps"] / 1e4, 0.5 * spread + cfg["slippage_bps"] / 1e4)


# --------------------------------------------------------------------------------------------------------- engine

def _median(xs: List[float]) -> Optional[float]:
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _std(xs: List[float]) -> Optional[float]:
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def cross_sectional(rows: Dict[str, Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    ro = [r["ret_open"] for r in rows.values() if r.get("ret_open") is not None]
    r30 = [r["ret_30m"] for r in rows.values() if r.get("ret_30m") is not None]
    return {"mkt_ret_open": sum(ro) / len(ro) if ro else None, "mkt_ret_30m": sum(r30) / len(r30) if r30 else None,
            "cs_dispersion": _std(ro)}


def find_events(rows_1000: Dict[str, Dict[str, Optional[float]]], ev: Mapping[str, Any]) -> Dict[str, float]:
    """Events from the 10:00 features: |gap| >= gap_abs_min or rel_vol >= k x the cross-sectional median."""
    med = _median([r["rel_vol"] for r in rows_1000.values() if r.get("rel_vol") is not None])
    out = {}
    for s, r in rows_1000.items():
        x = _div(r.get("rel_vol"), med) if med else None
        gap = r.get("gap")
        if (gap is not None and abs(gap) >= ev["gap_abs_min"]) or (x is not None and x >= ev["relvol_x_median_min"]):
            out[s] = x if x is not None else float("nan")
    return out


def coin_flip(trade_id: str) -> int:
    return 1 if int(hashlib.sha256(trade_id.encode()).hexdigest()[:8], 16) % 2 == 0 else -1


def decide(rows: Dict[str, Dict[str, Optional[float]]], events: Dict[str, float], model: TreeEnsemble,
           strat: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Score event names at one decision time; return the trades to open (<= k per side, largest |pred| first)."""
    cs = cross_sectional(rows)
    n_ev = float(len(events))
    cands = []
    for sym, x in events.items():
        r = rows.get(sym)
        if r is None:
            continue
        feats = dict(r)
        feats.update(cs)
        feats["rel_ret_open"] = (r["ret_open"] - cs["mkt_ret_open"]) if cs["mkt_ret_open"] is not None else None
        feats["abs_gap"] = abs(r["gap"]) if r.get("gap") is not None else None
        feats["relvol_x_median"] = None if x != x else x
        feats["n_events_today"] = n_ev
        pred = model.predict(feats)
        cost = cost_per_side(r.get("spread_est"), strat["cost"])
        if abs(pred) >= strat["margin"] * 2 * cost and pred != 0:
            cands.append({"symbol": sym, "side": 1 if pred > 0 else -1, "pred": pred, "cost_side": cost, "_feats": feats})
    out = []
    for side in (1, -1):
        cs_side = sorted((c for c in cands if c["side"] == side), key=lambda c: -abs(c["pred"]))
        out.extend(cs_side[: int(strat["k_per_side"])])
    for c in out:                                   # display only: what the model saw and why (explain.py)
        feats = c.pop("_feats")
        c["features"] = {k: (round(v, 6) if isinstance(v, float) and v == v else None) for k, v in feats.items()
                         if k in model.features}
        try:
            bias, contrib = tree_contributions(model.trees, model.features, model.baseline, feats)
            c["why"] = {"bias_bps": round(bias * 1e4, 3),
                        "top": [[f, round(v * 1e4, 3)] for f, v in sorted(contrib.items(), key=lambda kv: -abs(kv[1]))[:12]]}
        except Exception:                           # never let the explanation block a trade
            c["why"] = None
    return out


class EventH60:
    """One step = catch up everything the data clock allows: context, decisions, entries, exits."""

    def __init__(self, ml_dir: Optional[Path] = None, *, fetcher: Optional[Fetcher] = None,
                 model_path: Path = REGISTRY_FILE, delay_min: int = DATA_DELAY_MIN,
                 log: Callable[[str], None] = print) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        self.dir = self.ml_dir / LEDGER_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.doc = load_model(model_path)
        self.model = TreeEnsemble(self.doc["model"])
        self.strat = self.doc["strategy"]
        self.universe = list(self.doc["universe"]["symbols"])
        self.fetcher = fetcher or alpaca_fetcher
        self.delay = timedelta(minutes=delay_min)
        self.cal = LiteUSCalendar()
        self.log = log
        self._ctx_retry_at: Optional[datetime] = None

    # ---- files
    def _state_path(self) -> Path:
        return self.dir / "state.json"

    def _log_error(self, msg: str) -> None:
        try:
            with open(self.dir / "errors.log", "a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now(UTC).isoformat()} {msg}\n")
        except OSError:
            pass

    def _append(self, name: str, row: Mapping[str, Any]) -> None:
        with open(self.dir / name, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _blocked(self) -> Optional[str]:
        ctl = read_json(self.ml_dir / "ml_control.json") or {}
        if ctl.get("kill_switch"):
            return "KILL_SWITCH"
        if ctl.get("paused"):
            return "PAUSED"
        own = read_json(self.dir / "control.json") or {}
        if own.get("enabled") is False:
            return "DISABLED"
        return None

    # ---- data
    def _fetch(self, syms: Sequence[str], start: datetime, end: datetime, tf: str, adj: str) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {}
        for j in range(0, len(syms), SYMBOLS_PER_REQUEST):
            out.update(self.fetcher(syms[j:j + SYMBOLS_PER_REQUEST], start, end, tf, adj))
        return out

    def _beat(self, status: str, detail: str = "", now: Optional[datetime] = None) -> None:
        now = now or datetime.now(UTC)
        write_json_atomic(self.dir / "heartbeat.json", {"utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": status,
                                                         "detail": detail, "actions": []})

    def _context(self, today: date) -> Dict[str, Dict[str, Any]]:
        """Per-symbol context for `today`, built in batches of SYMBOLS_PER_REQUEST so memory stays small:
        daily bars (adjusted + raw) for 45 days and each of the previous 5 sessions' regular-hours 5m bars
        (one request window per session, no pre/post-market). Cached on disk for the day."""
        p = self.dir / f"context_{today.isoformat()}.json"
        cached = read_json(p)
        if isinstance(cached, dict) and cached.get("symbols"):
            return cached["symbols"]
        start = datetime.combine(today - timedelta(days=45), datetime.min.time(), tzinfo=NY_TZ).astimezone(UTC)
        end = datetime.combine(today, datetime.min.time(), tzinfo=NY_TZ).astimezone(UTC)
        prev_days, d = [], today
        while len(prev_days) < 5:
            d -= timedelta(days=1)
            if self.cal.is_trading_day(d):
                prev_days.append(d)
        prev_days.reverse()                                          # oldest first
        windows = []
        for pd_ in prev_days:
            o, cl = self.cal.regular_bounds(pd_)
            windows.append((pd_, o.astimezone(UTC), cl.astimezone(UTC), int((cl - o).total_seconds() // 60) // BAR_MIN))
        ctx: Dict[str, Dict[str, Any]] = {}
        for j in range(0, len(self.universe), SYMBOLS_PER_REQUEST):
            batch = self.universe[j:j + SYMBOLS_PER_REQUEST]
            adj = self.fetcher(batch, start, end, "1Day", "all")
            raw = self.fetcher(batch, start, end, "1Day", "raw")
            grids: Dict[str, List[Any]] = {s: [] for s in batch}
            for pd_, o_utc, c_utc, n in windows:
                bars = self.fetcher(batch, o_utc, c_utc, "5Min", "raw")
                for s in batch:
                    grids[s].append(day_grid(bars.get(s, []), o_utc, n))
                del bars
            for s in batch:
                try:
                    c = daily_context(adj.get(s, []), raw.get(s, []), today)
                    spreads = [x for x in (ar_spread(g) for g in grids[s]) if x is not None]
                    c["spread_est"] = sum(spreads) / len(spreads) if spreads else None
                    c["prev_last_hour"] = last_hour(grids[s][-1]) if grids[s] else None
                except Exception as exc:                          # one bad symbol must not block the other 499
                    self._log_error(f"context {s}: {type(exc).__name__}: {exc}")
                    c = {"prev_close_adj": None, "adv20": None, "d_vol20": None, "d_mom20": None,
                         "spread_est": None, "prev_last_hour": None}
                ctx[s] = c
            del adj, raw, grids
            self._beat("BUILDING_CONTEXT", f"{min(j + SYMBOLS_PER_REQUEST, len(self.universe))}/{len(self.universe)}")
        write_json_atomic(p, {"date": today.isoformat(), "symbols": ctx})
        for old in self.dir.glob("context_*.json"):
            if old != p and old.stat().st_mtime < time.time() - 7 * 86400:
                old.unlink()
        return ctx

    # ---- main step
    def step(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        now = now_utc or datetime.now(UTC)
        try:
            summary = self._step(now)
        except Exception as exc:
            self._beat("ERROR", f"{type(exc).__name__}: {str(exc)[:200]}", now)
            raise
        write_json_atomic(self.dir / "heartbeat.json", {"utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                         "status": summary.get("status"),
                                                         "data_clock_utc": summary.get("data_clock_utc"),
                                                         "actions": summary.get("actions", [])[-5:]})
        return summary

    def _step(self, now: datetime) -> Dict[str, Any]:
        data_clock = now - self.delay
        today = data_clock.astimezone(NY_TZ).date()
        bounds = self.cal.regular_bounds(today)
        st = read_json(self._state_path()) or {}
        if st.get("date") != today.isoformat():
            st = {"date": today.isoformat(), "done_rounds": [], "missed_rounds": [], "events": None,
                  "pending": [], "open": []}
        summary: Dict[str, Any] = {"date": today.isoformat(),
                                   "data_clock_utc": data_clock.strftime("%Y-%m-%dT%H:%M:%SZ"), "actions": []}
        if bounds is None:
            summary["status"] = "MARKET_CLOSED_DAY"
            return summary
        o_utc, c_utc = (b.astimezone(UTC) for b in bounds)
        if data_clock >= c_utc and not (st["open"] or st["pending"]):
            summary["status"] = "SESSION_CLOSED"                       # nothing left to do today
            return summary
        if data_clock >= o_utc - timedelta(minutes=30):
            if self._ctx_retry_at and now < self._ctx_retry_at:
                summary["status"] = "CONTEXT_RETRY_WAIT"
                return summary
            try:
                ctx = self._context(today)                            # once a day, cached on disk
            except Exception:
                self._ctx_retry_at = now + timedelta(minutes=10)      # do not hammer Alpaca after a failure
                raise
            self._ctx_retry_at = None
        else:
            summary["status"] = "WAITING"
            return summary
        n_slots = int((c_utc - o_utc).total_seconds() // 60) // BAR_MIN
        avail = max(0, min(n_slots, int((data_clock - o_utc).total_seconds() // 60) // BAR_MIN))   # closed slots
        rounds = [t for t in self.strat["rounds_min_after_open"] if t // BAR_MIN < n_slots]
        due_rounds = [t for t in rounds if t not in st["done_rounds"] and t // BAR_MIN <= avail]
        due_entries = [t for t in st["pending"] if t["entry_slot"] < avail]
        due_exits = [t for t in st["open"] if t["exit_slot"] < avail]
        if not (due_rounds or due_entries or due_exits):
            write_json_atomic(self._state_path(), st)
            summary["status"] = "IDLE"
            return summary
        syms = self.universe if due_rounds else sorted({t["symbol"] for t in due_entries + due_exits})
        bars = self._fetch(list(syms), o_utc, min(data_clock, c_utc), "5Min", "raw")
        grids = {s: day_grid(bars.get(s, []), o_utc, n_slots) for s in syms}
        grids = {s: g[:avail] + [None] * (n_slots - avail) for s, g in grids.items()}

        # 1) exits
        still = []
        for tr in st["open"]:
            ex = tr["exit_slot"]
            if ex >= avail:
                still.append(tr)
                continue
            g = grids.get(tr["symbol"]) or []
            px = next((b["close"] for b in reversed(g[: ex + 1]) if b and b["close"]), None)
            if px is None:
                still.append(tr)
                continue
            move = px / tr["entry_px"] - 1
            net = tr["side"] * move - 2 * tr["cost_side"]
            row = {**tr, "exit_px": px, "gross_bps": tr["side"] * move * 1e4, "net_bps": net * 1e4,
                   "random_net_bps": (coin_flip(tr["trade_id"]) * move - 2 * tr["cost_side"]) * 1e4,
                   "pnl_usd": net * NOTIONAL_PER_TRADE,
                   "exit_reason": "SESSION_END" if ex >= n_slots - 1 else "HORIZON",
                   "closed_data_utc": data_clock.strftime("%Y-%m-%dT%H:%M:%SZ")}
            self._append("trades.jsonl", row)
            summary["actions"].append(f"EXIT {tr['symbol']} {row['net_bps']:+.1f} bps")
        st["open"] = still

        # 2) entries (cancelled while the kill switch / pause is on)
        blocked = self._blocked()
        pend = []
        for tr in st["pending"]:
            if tr["entry_slot"] >= avail:
                pend.append(tr)
                continue
            b = (grids.get(tr["symbol"]) or [None] * n_slots)[tr["entry_slot"]]
            if blocked or not b or not b["open"] or (b["volume"] or 0) <= 0:
                self._append("decisions.jsonl", {**tr, "decision": "SKIP", "reason": blocked or "NO_ENTRY_BAR"})
                continue
            st["open"].append({**tr, "entry_px": b["open"]})
            summary["actions"].append(f"ENTER {tr['symbol']} {'LONG' if tr['side'] > 0 else 'SHORT'} @ {b['open']}")
        st["pending"] = pend

        # 3) decisions; a round that is more than one bar late (service restarted, outage) is recorded as missed
        for t_min in due_rounds:
            rows = {s: r for s in self.universe
                    if (r := symbol_features(grids.get(s) or [None] * n_slots, t_min, ctx.get(s, {}))) is not None}
            if st["events"] is None and t_min == self.strat["event"]["decided_at_min_after_open"]:
                st["events"] = find_events(rows, self.strat["event"])
            st["done_rounds"].append(t_min)
            late = avail - t_min // BAR_MIN > 1
            if st["events"] is None or late:
                st["missed_rounds"].append(t_min)
                self._append("decisions.jsonl", {"date": today.isoformat(), "tod_min": t_min, "decision": "MISSED",
                                                 "reason": "LATE" if late else "NO_EVENT_LIST"})
                continue
            if blocked:
                self._append("decisions.jsonl", {"date": today.isoformat(), "tod_min": t_min, "decision": "BLOCKED",
                                                 "reason": blocked, "events": len(st["events"])})
                continue
            busy = {o["symbol"] for o in st["open"] + st["pending"]}
            taken = decide(rows, {s: x for s, x in st["events"].items() if s not in busy}, self.model, self.strat)
            entry_slot = t_min // BAR_MIN
            exit_slot = min(entry_slot + self.strat["horizon_min"] // BAR_MIN - 1, n_slots - 1)
            for c in taken:
                st["pending"].append({"trade_id": f"{today.isoformat()}_{t_min}_{c['symbol']}", "date": today.isoformat(),
                                      "tod_min": t_min, "symbol": c["symbol"], "side": c["side"], "pred": c["pred"],
                                      "cost_side": c["cost_side"], "entry_slot": entry_slot, "exit_slot": exit_slot,
                                      "model_sha": self.doc.get("sha256"), "features": c.get("features"),
                                      "why": c.get("why")})
            self._append("decisions.jsonl", {"date": today.isoformat(), "tod_min": t_min, "decision": "ROUND",
                                             "events": len(st["events"]),
                                             "scored": sum(1 for s in st["events"] if s in rows),
                                             "taken": [[c["symbol"], c["side"], round(c["pred"] * 1e4, 1)] for c in taken]})
            summary["actions"].append(f"ROUND {t_min}: {len(st['events'])} events, {len(taken)} trades")
        write_json_atomic(self._state_path(), st)
        self.write_summary()
        summary["status"] = "OK"
        return summary

    def write_summary(self) -> Dict[str, Any]:
        trades = []
        p = self.dir / "trades.jsonl"
        if p.exists():
            trades = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        by_day: Dict[str, Dict[str, float]] = {}
        for t in trades:
            dd = by_day.setdefault(t["date"], {"net_bps": 0.0, "random_net_bps": 0.0, "trades": 0})
            dd["net_bps"] += t["net_bps"]
            dd["random_net_bps"] += t["random_net_bps"]
            dd["trades"] += 1
        n = len(trades)
        doc = {
            "model_id": MODEL_ID, "model_sha": self.doc.get("sha256"), "margin": self.strat["margin"],
            "k_per_side": self.strat["k_per_side"], "universe_size": len(self.universe),
            "trades": n, "net_bps_sum": sum(t["net_bps"] for t in trades),
            "net_bps_avg": (sum(t["net_bps"] for t in trades) / n) if n else None,
            "random_net_bps_sum": sum(t["random_net_bps"] for t in trades),
            "gross_bps_sum": sum(t["gross_bps"] for t in trades),
            "win_rate": (sum(1 for t in trades if t["net_bps"] > 0) / n) if n else None,
            "long_trades": sum(1 for t in trades if t["side"] > 0), "short_trades": sum(1 for t in trades if t["side"] < 0),
            "by_day": by_day, "recent": trades[-50:],
            "state": read_json(self._state_path()) or {}, "blocked": self._blocked(),
            "updated_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        write_json_atomic(self.dir / "summary.json", doc)
        return doc


def alpaca_fetcher(symbols: Sequence[str], start: datetime, end: datetime, tf: str, adj: str) -> Dict[str, List[Dict[str, Any]]]:
    import alpaca                                                   # repo-root helper: market-data GETs only
    if not alpaca.configured():
        raise alpaca.AlpacaError("Alpaca paper keys not configured or non-paper key refused")
    out: Dict[str, List[Dict[str, Any]]] = {str(s).upper(): [] for s in symbols}
    token = None
    for _ in range(50):
        params = {"symbols": ",".join(out), "timeframe": tf, "feed": "sip", "adjustment": adj, "limit": 10000,
                  "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")}
        if token:
            params["page_token"] = token
        doc = alpaca._get("/v2/stocks/bars", params, timeout=20) or {}
        for s, rows in (doc.get("bars") or {}).items():
            if s.upper() in out and isinstance(rows, list):
                out[s.upper()].extend(rows)
        token = doc.get("next_page_token")
        if not token:
            break
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_shadow.event_h60", description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args(argv)
    eng = EventH60(log=lambda s: print(s, flush=True))
    if a.loop:
        while True:
            try:
                s = eng.step()
                if s.get("actions"):
                    print(json.dumps(s), flush=True)
            except Exception as exc:                                # keep running; the next minute retries
                print(f"[event_h60] step failed: {type(exc).__name__}: {exc}", flush=True)
                try:
                    with open(eng.dir / "errors.log", "a", encoding="utf-8") as fh:
                        fh.write(f"{datetime.now(UTC).isoformat()} {type(exc).__name__}: {exc}\n")
                except OSError:
                    pass
            time.sleep(60 - datetime.now(UTC).second + 5)            # 5 s after each minute
    print(json.dumps(eng.step(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
