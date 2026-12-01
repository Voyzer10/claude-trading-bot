"""Multi-instrument portfolio orchestration for ONE V6 paper book, around the unchanged Modules A-E.

Each instrument runs its own Module E ExecutionStream (the authoritative simulator: entries at the next open,
structural SL, opposing-pool TP, STOP_FIRST exits, fees, slippage). The portfolio decides which Module E entries are
BOOKED into the book's ledger:

  1. one open position per book (across all its instruments)        -> BOOK_POSITION_LIMIT
  2. the book's daily loss latch (2% of start-of-day equity, CK-23)   -> BOOK_DAILY_LOSS
  3. risk: Module E's loss estimate <= 1% of current book equity     -> BOOK_RISK_EXCEEDED
  4. margin: Module E's required margin <= book cash                  -> BOOK_INSUFFICIENT_CASH

An entry that fails a gate is recorded as a rejection (`NO_TRADE`); its setup_id is added to `self.shadow`, and
the book gate prevents it from entering or mutating the instrument's ExecutionStream account state (no fee/cash
debit, no open shadow position, no false daily-loss latch). Booked trades use Module E's fills, quantity, fees
and P&L unchanged (no recomputation), so book figures equal Module E figures.

NOT APPROVED design points (kept explicit, see v6_runtime/README.md): Module E sizes on the instrument stream's own
equity (which starts at the book budget); the book only enforces the 1% / margin limits above. Simultaneous entries on
different instruments at the same timestamp are resolved in instrument-id order.

Recovery: every validated input (candle or data event) is appended to journal.jsonl BEFORE it changes any state
(write-ahead). After a restart, `recover()` replays the journal through fresh streams; bookings already in the ledger
are verified against the replayed Module E records (never booked twice); a mismatch stops the book (LedgerCorrupt).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from scanner_v6.data.candle_models import Candle
from scanner_v6.data.market_config import MarketDataConfig, SessionCalendar
from scanner_v6.entry.candlesticks import CandlestickConfig
from scanner_v6.exit import execution as E
from scanner_v6.exit.execution_config import ExecutionConfig
from scanner_v6.exit.sizing import RISK_FRACTION

from . import identity
from .ledger import BookLedger, D, LedgerCorrupt
from .paths import DataRoot

BOOK_POSITION_LIMIT = "BOOK_POSITION_LIMIT"
BOOK_DAILY_LOSS = "BOOK_DAILY_LOSS"
BOOK_RISK_EXCEEDED = "BOOK_RISK_EXCEEDED"
BOOK_INSUFFICIENT_CASH = "BOOK_INSUFFICIENT_CASH"
BOOK_MTM_UNSCORABLE = "BOOK_MTM_UNSCORABLE"
BOOK_SHORT_NOT_READY = "BOOK_SHORT_NOT_READY"


class PortfolioError(RuntimeError):
    pass


class DuplicateInput(PortfolioError):
    pass


@dataclass(frozen=True)
class InstrumentSpec:
    instrument_id: str
    book_id: str
    timeframe: str
    market: MarketDataConfig
    execution: ExecutionConfig
    candlestick: Optional[CandlestickConfig] = None
    data_source: Optional[str] = None      # e.g. "alpaca iex real-time (single venue, not consolidated)"
    shorts_enabled: bool = True            # False: SELL (short) entries are refused at the book (BOOK_SHORT_NOT_READY)


def _ser_candle(c: Candle) -> Dict[str, Any]:
    return {"index": c.index, "ts": c.ts.isoformat(), "o": repr(c.open), "h": repr(c.high), "l": repr(c.low),
            "c": repr(c.close), "v": repr(c.volume)}


def _de_candle(d: Dict[str, Any]) -> Candle:
    return Candle(d["index"], datetime.fromisoformat(d["ts"]), float(d["o"]), float(d["h"]), float(d["l"]),
                  float(d["c"]), float(d["v"]))


def _s(v: Any) -> Optional[str]:
    return None if v is None else str(v)


class Portfolio:
    def __init__(self, root: DataRoot, ledger: BookLedger, instruments: List[InstrumentSpec], *, journal: bool = True):
        if not instruments:
            raise PortfolioError("a portfolio needs at least one instrument")
        ids = [i.instrument_id for i in instruments]
        if len(ids) != len(set(ids)):
            raise PortfolioError("duplicate instrument ids: %s" % ids)
        for i in instruments:
            if i.book_id != ledger.book_id:
                raise PortfolioError("instrument %s belongs to book %s, not %s" % (i.instrument_id, i.book_id,
                                                                                    ledger.book_id))
            if i.market.session is None:
                raise PortfolioError("instrument %s has no session calendar" % i.instrument_id)
        self.root, self.ledger, self.journal_on = root, ledger, journal
        self.specs = {i.instrument_id: i for i in sorted(instruments, key=lambda s: s.instrument_id)}
        self.streams = self._new_streams()
        self.shadow: set = set()
        self.mtm: Optional[Dict[str, Any]] = None
        self.last_day: Optional[str] = None
        self.unscorable_days: set = set()
        self.replaying = False
        self._entry_decisions: Dict[str, Tuple[str, Optional[str]]] = {}
        self._replayed_count: int = 0
        self._live_seen: bool = False
        self._last_candle_info: Optional[Tuple[str, Candle]] = None
        self._signal_keys = {self._sig_key(r) for r in root.read_jsonl(*self._signals_file())}

    def _new_streams(self) -> Dict[str, E.ExecutionStream]:
        return {
            iid: E.ExecutionStream(
                iid, s.timeframe, s.market, s.execution, s.candlestick,
                entry_gate=lambda cand, iid=iid: self._gate_entry(iid, cand),
            )
            for iid, s in self.specs.items()
        }

    # ------------------------------------------------------------ files
    def _journal_file(self) -> tuple:
        return ("journal", "%s.jsonl" % self.ledger.book_id)

    def _signals_file(self) -> tuple:
        return ("signals", "%s.jsonl" % self.ledger.book_id)

    @staticmethod
    def _sig_key(r: Dict[str, Any]) -> tuple:
        return (r.get("instrument"), r.get("setup_id"), r.get("stage"), r.get("index"), r.get("book_decision"))

    # ------------------------------------------------------------ inputs
    def on_candle(self, instrument_id: str, c: Candle) -> List[Dict[str, Any]]:
        st = self._stream(instrument_id)
        st.d.check_candle(c)                    # pure validation (F-D1/F-E1): nothing is journaled or changed if invalid
        if self.journal_on and not self.replaying:
            self.root.append_jsonl({"kind": "candle", "instrument": instrument_id, "candle": _ser_candle(c)},
                                   *self._journal_file())
        if self.replaying:
            # the ledger already holds the FINAL state: during replay nothing is derived from it (no day-start
            # equity, no MTM, no daily-loss latch); MTM is rebuilt once after the replay ends
            day = self._day(instrument_id, c.ts)
            if day in self.ledger.state["day_start_equity"]:
                self.last_day = day
            changed = st.on_candle(c)
            self._last_candle_info = (instrument_id, c)
            return [o for o in (self._handle(instrument_id, c, r) for r in changed) if o is not None]
        self._live_seen = True
        self._day_rollover(instrument_id, c)
        changed = st.on_candle(c)
        out = [self._handle(instrument_id, c, r) for r in changed]
        self._update_mtm(instrument_id, c)
        self._check_daily_loss(instrument_id, c)
        self._last_candle_info = (instrument_id, c)
        return [o for o in out if o is not None]

    def on_data_interrupted(self, instrument_id: str, ts: datetime) -> List[Dict[str, Any]]:
        return self._data(instrument_id, "DATA_INTERRUPTED", ts)

    def on_data_resumed(self, instrument_id: str, ts: datetime) -> List[Dict[str, Any]]:
        return self._data(instrument_id, "DATA_RESUMED", ts)

    def _data(self, instrument_id: str, state: str, ts: datetime) -> List[Dict[str, Any]]:
        st = self._stream(instrument_id)
        changed = st.mark_data_interrupted(ts) if state == "DATA_INTERRUPTED" else st.mark_data_resumed(ts)
        if self.journal_on and not self.replaying:
            self.root.append_jsonl({"kind": state, "instrument": instrument_id, "ts": ts.isoformat()},
                                   *self._journal_file())
        c = st.candles[-1] if st.candles else None
        return [o for o in (self._handle(instrument_id, c, r) for r in changed) if o is not None]

    def _stream(self, instrument_id: str) -> E.ExecutionStream:
        try:
            return self.streams[instrument_id]
        except KeyError:
            raise PortfolioError("instrument %s is not configured in book %s" % (instrument_id,
                                                                                self.ledger.book_id)) from None

    # ------------------------------------------------------------ recovery
    def recover(self) -> int:
        """Replay the journal into fresh streams (call on a new Portfolio before any live input). Returns the number of
        journal entries replayed. Bookings are verified, never repeated. Idempotent across repeated calls."""
        entries = self.root.read_jsonl(*self._journal_file())
        if self._replayed_count == len(entries) and not self._live_seen:
            return len(entries)
        if self._live_seen or self._replayed_count > 0 or any(
            st.candles or st.d.data_changes for st in self.streams.values()
        ):
            self.streams = self._new_streams()
            self.shadow.clear()
            self.mtm = None
            self.last_day = None
            self.unscorable_days.clear()
            self._entry_decisions.clear()
            self._last_candle_info = None
            self._replayed_count = 0
            self._live_seen = False
        self.replaying = True
        try:
            for e in entries:
                if e["kind"] == "candle":
                    self.on_candle(e["instrument"], _de_candle(e["candle"]))
                else:
                    self._data(e["instrument"], e["kind"], datetime.fromisoformat(e["ts"]))
        finally:
            self.replaying = False
        self._replayed_count = len(entries)
        ot = self.ledger.open_trade
        if ot is not None:
            rec = self.streams[ot["instrument"]].record(ot["setup_id"]) if ot["instrument"] in self.streams else None
            if rec is None or rec.status != E.ENTERED:
                raise LedgerCorrupt("book %s: open trade %s is not open after replay" % (self.ledger.book_id,
                                                                                         ot["setup_id"]))
            st = self.streams[ot["instrument"]]
            if st.candles:
                self._update_mtm(ot["instrument"], st.candles[-1])
        if self._last_candle_info is not None:
            last_iid, last_c = self._last_candle_info
            last_day = self._day(last_iid, last_c.ts)
            if last_day in self.ledger.state["day_start_equity"]:
                self.last_day = last_day
            elif not self._has_trade_on_day(last_day):
                if ot is None:
                    self.ledger.mark_day_start(last_day, self.ledger.cash())
                    self.last_day = last_day
                else:
                    sod_eq = self._recover_open_sod(ot, last_day)
                    if sod_eq is not None:
                        self.ledger.mark_day_start(last_day, sod_eq)
                        self.last_day = last_day
                    else:
                        self.unscorable_days.add(last_day)
            else:
                self.unscorable_days.add(last_day)
            self._check_daily_loss(last_iid, last_c)
        return len(entries)

    # ------------------------------------------------------------ booking
    def _handle(self, iid: str, c: Optional[Candle], r: E.TradeRecord) -> Optional[Dict[str, Any]]:
        decision, detail = self._entry_decisions.pop(r.setup_id, (None, None))
        if decision is None:
            if r.status == E.ENTERED and c is not None and r.entry_index == c.index:
                decision, detail = self._entry(iid, r)
            elif r.status in E.EXIT_STATUSES:
                decision, detail = self._exit(iid, c, r)
        return self._signal(iid, c, r, decision, detail)

    def _equity_now(self) -> Tuple[str, Optional[Decimal]]:
        if self.ledger.open_trade is None:
            return "OK", self.ledger.cash()
        if self.mtm and self.mtm.get("status") == "OK":
            return "OK", self.ledger.cash() + D(self.mtm["unrealized"]) - D(self.mtm["est_exit_fee"])
        return E.UNSCORABLE, None

    def _gate_entry(self, iid: str, r: E.TradeRecord) -> Tuple[Optional[str], Optional[str]]:
        code, decision, detail = self._evaluate_entry(iid, r)
        self._entry_decisions[r.setup_id] = (decision, detail)
        if code is not None:
            return code, detail or code
        return None, None

    def _entry(self, iid: str, r: E.TradeRecord) -> Tuple[str, Optional[str]]:
        _, decision, detail = self._evaluate_entry(iid, r)
        return decision, detail

    def _evaluate_entry(self, iid: str, r: E.TradeRecord) -> Tuple[Optional[str], str, Optional[str]]:
        led = self.ledger
        if led.seen(r.setup_id):                                     # replay after a restart: verify, do not re-book
            ot = led.open_trade
            booked = next((t for t in led.trades() if t["setup_id"] == r.setup_id), None)
            if booked is None:
                self.shadow.add(r.setup_id)
                rej = next((x for x in led.state["rejections"] if x["setup_id"] == r.setup_id), None)
                rej_code = rej["code"] if rej and rej.get("code") else BOOK_RISK_EXCEEDED
                rej_why = rej.get("detail") if rej else None
                return rej_code, "REJECTED (journal)", rej_why
            if booked["entry_fill"] != str(r.entry_fill) or booked["quantity"] != str(r.quantity):
                raise LedgerCorrupt("replayed entry %s differs from the ledger" % r.setup_id)
            return None, "BOOKED (verified)", None if ot else "already closed"
        day = self._day(iid, r.history[-1].ts)
        st, equity = self._equity_now()
        code: Optional[str] = None
        why = ""
        spec = self.specs[iid]
        if r.side == "SELL" and not spec.shorts_enabled:
            code, why = BOOK_SHORT_NOT_READY, "short-side assumptions are not all approved for book %s" % led.book_id
        elif led.open_trade is not None:
            code, why = BOOK_POSITION_LIMIT, "book %s already holds %s" % (led.book_id, led.open_trade["setup_id"])
        elif day in led.state["latched_days"]:
            code, why = BOOK_DAILY_LOSS, "daily loss latch for %s" % day
        elif day in self.unscorable_days or day not in led.state["day_start_equity"]:
            code, why = BOOK_MTM_UNSCORABLE, "start-of-day equity for %s is unavailable or unscorable" % day
        elif st != "OK" or equity is None:
            code, why = BOOK_MTM_UNSCORABLE, "book equity is not scorable"
        elif r.loss_estimate is None or r.loss_estimate > RISK_FRACTION * equity:
            code, why = BOOK_RISK_EXCEEDED, "loss estimate %s > 1%% of book equity %s" % (r.loss_estimate, equity)
        elif r.required_margin is None or r.required_margin > led.cash():
            code, why = BOOK_INSUFFICIENT_CASH, "required margin %s > book cash %s" % (r.required_margin, led.cash())
        if code is not None:
            self.shadow.add(r.setup_id)
            led.record_rejection(r.setup_id, iid, code, why)
            return code, "REJECTED", "%s: %s" % (code, why)
        if r.entry_open is None or r.entry_fill is None or r.quantity is None or r.entry_fee is None:
            raise LedgerCorrupt("entry %s is missing required fill fields" % r.setup_id)
        entry_open, entry_fill, quantity, entry_fee = r.entry_open, r.entry_fill, r.quantity, r.entry_fee
        raw_mult = spec.execution.contract_multiplier
        M = raw_mult if isinstance(raw_mult, Decimal) else D(raw_mult)
        led.book_entry({
            "setup_id": r.setup_id, "instrument": iid, "market": led.state["market"], "data_source": spec.data_source,
            "timeframe": spec.timeframe, "side": r.side, "entry_index": r.entry_index,
            "entry_ts": r.history[-1].ts.isoformat(), "entry_open": _s(entry_open), "entry_fill": _s(entry_fill),
            "quantity": _s(quantity), "contract_multiplier": _s(M), "sl": _s(r.sl), "tp": _s(r.tp),
            "tp_pool_id": r.tp_pool_id, "entry_fee": _s(entry_fee), "loss_estimate": _s(r.loss_estimate),
            "net_rr": _s(r.net_rr), "required_margin": _s(r.required_margin), "risk_budget": _s(r.risk_budget),
            "entry_slippage": _s(abs(entry_fill - entry_open) * quantity * M),
            "position_side": "LONG" if r.side == "BUY" else "SHORT",
            "entry_fee_components": self._fee_parts(spec, entry_fill, quantity, r.side, r.history[-1].ts,
                                                    entry_fee),
        })
        return None, "BOOKED", None

    def _exit(self, iid: str, c: Optional[Candle], r: E.TradeRecord) -> Tuple[Optional[str], Optional[str]]:
        led = self.ledger
        if r.setup_id in self.shadow:
            return "SHADOW", "not booked"
        ot = led.open_trade
        if ot is None or ot["setup_id"] != r.setup_id:
            closed = next((t for t in led.state["closed_trades"] if t["setup_id"] == r.setup_id), None)
            if closed is not None:                                    # replay: verify
                if closed["exit_fill"] != str(r.exit_fill) or closed["realized_pnl"] != str(r.realized_pnl):
                    raise LedgerCorrupt("replayed exit %s differs from the ledger" % r.setup_id)
                return "BOOKED (verified)", None
            raise LedgerCorrupt("exit of %s, which the book does not hold" % r.setup_id)
        M = D(ot["contract_multiplier"])
        if r.exit_fill is None or r.quantity is None or r.exit_fee is None:
            raise LedgerCorrupt("exit %s is missing required fill fields" % r.setup_id)
        exit_fill, quantity, exit_fee = r.exit_fill, r.quantity, r.exit_fee
        if r.status == E.TARGET_HIT:
            ref = r.tp
        elif r.status == E.EOD_FLATTEN:                               # market exit at the close (or next open)
            if c is None:
                raise LedgerCorrupt("EOD_FLATTEN exit of %s requires a candle" % r.setup_id)
            ref = D(repr(c.open)) if r.exit_gap else D(repr(c.close))
        else:
            ref = D(repr(c.open)) if r.exit_gap and c is not None else r.sl
        if ref is None:
            raise LedgerCorrupt("exit %s is missing exit reference price" % r.setup_id)
        exit_side = "SELL" if r.side == "BUY" else "BUY"
        led.book_exit(r.setup_id, {
            "status": r.status, "exit_index": r.exit_index, "exit_ts": r.history[-1].ts.isoformat(),
            "exit_fill": _s(exit_fill), "exit_gap": r.exit_gap, "exit_fee": _s(exit_fee),
            "gross_pnl": _s(r.gross_pnl), "realized_pnl": _s(r.realized_pnl),
            "exit_reference": _s(ref), "exit_slippage": _s(abs(exit_fill - ref) * quantity * M),
            "exit_reason": r.status, "exit_detail": r.detail if r.status == E.EOD_FLATTEN else None,
            "exit_fee_components": self._fee_parts(self.specs[iid], exit_fill, quantity, exit_side,
                                                   r.history[-1].ts, exit_fee),
        })
        self.mtm = None
        return "BOOKED", None

    @staticmethod
    def _fee_parts(spec: InstrumentSpec, price: Decimal, qty: Decimal, fill_side: str, at: datetime,
                   total: Decimal) -> Optional[Dict[str, str]]:
        """Fee components of one fill for the audit trail (only for schedules that expose them). They must add up to
        Module E's fee for that fill, otherwise the booking stops (LedgerCorrupt)."""
        fs = spec.execution.fee_schedule
        comp_fn = getattr(fs, "components", None) if fs is not None else None
        if comp_fn is None:
            return None
        parts = comp_fn(price, qty, spec.execution.contract_multiplier, fill_side=fill_side, at=at)
        if sum(parts.values(), D(0)) != total:
            raise LedgerCorrupt("fee components %s do not add up to Module E's fee %s" % (parts, total))
        return {k: str(v) for k, v in parts.items()}

    # ------------------------------------------------------------ MTM, days, daily loss
    def _session(self, iid: str) -> SessionCalendar:
        cal = self.specs[iid].market.session
        if cal is None:
            raise PortfolioError("instrument %s has no session calendar" % iid)
        return cal

    def _tz(self, iid: str) -> ZoneInfo:
        return ZoneInfo(self._session(iid).timezone)

    def _day(self, iid: str, ts: datetime) -> str:
        st = self.streams[iid]
        cal = self._session(iid)
        if cal.kind is not E.SessionKind.CONTINUOUS or st.cfg.trading_day_start is not None:
            res = st._day(ts)
            if res is not None:
                return res[0]
        return ts.astimezone(self._tz(iid)).date().isoformat()

    def _trade_day(self, iid: Optional[str], ts_iso: Optional[str]) -> Optional[str]:
        if not ts_iso:
            return None
        dt = datetime.fromisoformat(ts_iso)
        return self._day(iid, dt) if iid in self.streams else dt.date().isoformat()

    def _has_trade_on_day(self, day: str) -> bool:
        for t in self.ledger.trades():
            iid = t.get("instrument")
            if self._trade_day(iid, t.get("entry_ts")) == day or self._trade_day(iid, t.get("exit_ts")) == day:
                return True
        return False

    def _recover_open_sod(self, ot: Dict[str, Any], day: str) -> Optional[Decimal]:
        iid = ot["instrument"]
        st = self.streams.get(iid)
        if st is None:
            return None
        rec = st.record(ot["setup_id"])
        prev = [c for c in st.candles if self._day(iid, c.ts) != day]
        if not prev:
            return None
        last_prev = prev[-1]
        status, est, _ = st.estimate_exit(rec, D(repr(last_prev.close)), at=last_prev.ts)
        if status != "OK" or est is None:
            return None
        return self.ledger.cash() + est[2] - est[3]

    def _day_rollover(self, iid: str, c: Candle) -> None:
        day = self._day(iid, c.ts)
        if day in self.ledger.state["day_start_equity"]:
            if day not in self.unscorable_days:
                self.last_day = day
            return
        if day in self.unscorable_days:
            return
        if self._has_trade_on_day(day):
            self.unscorable_days.add(day)
            return
        st, eq = self._equity_now()
        if st == "OK" and eq is not None:
            self.ledger.mark_day_start(day, eq)
            self.last_day = day
        else:
            self.unscorable_days.add(day)

    def _update_mtm(self, iid: str, c: Candle) -> None:
        ot = self.ledger.open_trade
        if ot is None or ot["instrument"] != iid:
            return
        st = self.streams[iid]
        try:
            rec = st.record(ot["setup_id"])
        except KeyError:
            raise LedgerCorrupt("book %s holds %s, unknown to the %s stream" % (self.ledger.book_id, ot["setup_id"],
                                                                                iid)) from None
        status, est, why = st.estimate_exit(rec, D(repr(c.close)), at=c.ts)
        if status != "OK" or est is None:
            self.mtm = {"status": E.UNSCORABLE, "reason": why}
        else:
            self.mtm = {"status": "OK", "mark": str(est[0]), "est_exit_fill": str(est[1]), "unrealized": str(est[2]),
                        "est_exit_fee": str(est[3]), "at": c.ts.isoformat()}

    def _check_daily_loss(self, iid: str, c: Candle) -> None:
        day = self._day(iid, c.ts)
        sod = self.ledger.state["day_start_equity"].get(day)
        st, eq = self._equity_now()
        if st != "OK" or eq is None:
            self.unscorable_days.add(day)
            return
        if sod is None:
            return
        if D(sod) - eq >= E.DAILY_LOSS_FRACTION * D(sod):
            self.ledger.latch_day(day, "equity %s <= start-of-day %s - 2%%" % (eq, sod))

    # ------------------------------------------------------------ signals log
    def _signal(self, iid: str, c: Optional[Candle], r: E.TradeRecord, decision: Optional[str],
                detail: Optional[str]) -> Optional[Dict[str, Any]]:
        spec = self.specs[iid]
        last = r.history[-1]
        tz = self._tz(iid)
        sig = identity.stamp({
            "book_id": self.ledger.book_id, "instrument": iid, "market": self.ledger.state["market"],
            "timeframe": spec.timeframe, "setup_id": r.setup_id, "stage": r.status, "index": last.index,
            "ts_utc": last.ts.isoformat(), "ts_local": last.ts.astimezone(tz).isoformat(), "direction": r.side,
            "entry_reference": _s(r.entry_open if r.entry_open is not None else r.confirmation_close),
            "entry_fill": _s(r.entry_fill), "stop_loss": _s(r.sl), "target": _s(r.tp), "quantity": _s(r.quantity),
            "confirmation_index": r.confirmation_index, "result": r.result,
            "rejection_reason": r.reason_code or r.disposition_reason, "blocked_by": list(r.blocked_by),
            "data_quality": r.data_state, "data_source": spec.data_source, "book_decision": decision, "book_detail": detail,
            "shadow": r.setup_id in self.shadow,
        })
        key = self._sig_key(sig)
        if self.replaying or key in self._signal_keys:     # replay re-derives signals already logged: never re-log
            return sig
        self._signal_keys.add(key)
        self.root.append_jsonl(sig, *self._signals_file())
        return sig

    # ------------------------------------------------------------ view
    def summary(self) -> Dict[str, Any]:
        day = self.last_day
        return self.ledger.summary(self.mtm if self.ledger.open_trade else None, day)
