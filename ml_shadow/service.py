"""Live/offline shadow scoring service: bar fetching, feature extraction, inference, t+12 outcome settlement, and drift."""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .alerts_ml import evaluate_and_dispatch_alerts
from . import paper_sim
from .config import (
    COHORT1_SYMBOLS,
    CORE_23_FEATURES,
    CYCLE_GRACE_SECONDS,
    CYCLE_SECONDS,
    HEARTBEAT_STALE_SECONDS,
    MAX_LOG_LINES,
    MAX_OUTCOME_HISTORY,
    MAX_PREDICTION_HISTORY,
    append_jsonl,
    get_ml_dir,
    iso_utc,
    load_control,
    parse_iso_utc,
    read_json,
    read_jsonl,
    write_json_atomic,
)
from .features_lite import LiteBar, LiteUSCalendar, bars_to_lite_bars, compute_latest_core_23_features
from .metrics import compute_feature_drift_psi, compute_scorecard
from .registry import DeployedModel, available_model_ids, load_deployed_model

FEATURE_SCHEMA_VERSION = "1.0.0"
# v2: closed bars only (v1 scored the still-forming 5m bar), delayed-SIP feed option, paper simulator.
LEDGER_VERSION = "2"
# Bars of the current session needed before the in-session features (12-bar returns / volatility) exist.
SESSION_WARMUP_BARS = 13
LEDGER_FILES = (
    "ml_predictions.jsonl",
    "ml_outcomes.jsonl",
    paper_sim.PAPER_STATE_FILE,
    paper_sim.PAPER_TRADES_FILE,
    paper_sim.PAPER_DECISIONS_FILE,
)

# Live feed. "sip_delayed" (default) reads consolidated SIP bars 16 minutes late, which the free Alpaca plan
# allows and which matches the SIP data the model was trained on; "iex" is real time but IEX-only (~2-4% of
# volume), so its OHLC and volume differ from training.
FEED_MODES = {"sip_delayed": ("sip", 16), "iex": ("iex", 0)}
DEFAULT_FEED_MODE = "sip_delayed"


def resolve_feed_mode(mode: Optional[str] = None) -> Tuple[str, str, int]:
    """(mode, alpaca feed, delay minutes) from the argument or ML_SHADOW_FEED."""
    m = (mode or os.environ.get("ML_SHADOW_FEED", "") or DEFAULT_FEED_MODE).strip().lower()
    if m not in FEED_MODES:
        m = DEFAULT_FEED_MODE
    feed, delay = FEED_MODES[m]
    return m, feed, delay
NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc

BarsFetcher = Callable[[Sequence[str], datetime, datetime], Dict[str, List[Dict[str, Any]]]]


def default_alpaca_bars_fetcher(
    symbols: Sequence[str],
    start_utc: datetime,
    end_utc: datetime,
    *,
    feed: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch raw 5Min bars (SIP or IEX, see ML_SHADOW_FEED) through alpaca.py (paper key, data only)."""
    import alpaca

    if not alpaca.configured():
        raise alpaca.AlpacaError("Alpaca paper keys not configured or non-paper key refused")

    syms = [str(s).upper() for s in symbols if s]
    if not syms:
        return {}

    grouped: Dict[str, List[Dict[str, Any]]] = {s: [] for s in syms}
    token: Optional[str] = None
    for _ in range(10):
        params: Dict[str, Any] = {
            "symbols": ",".join(syms),
            "timeframe": "5Min",
            "feed": feed or resolve_feed_mode()[1],
            "adjustment": "raw",
            "limit": 10000,
            "start": start_utc.astimezone(UTC_TZ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_utc.astimezone(UTC_TZ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if token:
            params["page_token"] = token
        doc = alpaca._get("/v2/stocks/bars", params, timeout=12) or {}
        bars_map = doc.get("bars") or {}
        for sym, rows in bars_map.items():
            su = str(sym).upper()
            if su in grouped and isinstance(rows, list):
                grouped[su].extend(rows)
        token = doc.get("next_page_token")
        if not token:
            break

    for su in grouped:
        grouped[su].sort(key=lambda b: str(b.get("t") or ""))
    return grouped


def _prediction_id(symbol: str, bar_ts: str, model_id: str) -> str:
    raw = f"{symbol}|{bar_ts}|{model_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _classify_bps(forward_bps: float, threshold_bps: float) -> Tuple[int, str]:
    if forward_bps > threshold_bps:
        return 1, "UP"
    if forward_bps < -threshold_bps:
        return -1, "DOWN"
    return 0, "NEUTRAL"


def _settle_outcomes(
    predictions: Sequence[Mapping[str, Any]],
    existing_outcomes: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, Sequence[LiteBar]],
    *,
    horizon_bars: int = 12,
    now_utc: datetime,
) -> List[Dict[str, Any]]:
    """Resolve unsettled SCORED predictions once t+12 same-session bars close."""
    settled_ids = {str(o.get("prediction_id")) for o in existing_outcomes if o.get("prediction_id")}
    candles_index: Dict[str, Tuple[List[LiteBar], Dict[str, int]]] = {}
    for sym, cs in candles_by_symbol.items():
        idx_map = {iso_utc(c.timestamp_start_utc): idx for idx, c in enumerate(cs)}
        candles_index[sym] = (list(cs), idx_map)

    new_outcomes: List[Dict[str, Any]] = []
    for p in predictions:
        if p.get("status") != "SCORED":
            continue
        pid = str(p.get("prediction_id") or "")
        if not pid or pid in settled_ids:
            continue
        sym = str(p.get("symbol") or "").upper()
        bar_ts = str(p.get("bar_ts") or "")
        pair = candles_index.get(sym)
        if pair is None:
            continue
        cs, idx_map = pair
        idx = idx_map.get(bar_ts)
        if idx is None:
            continue
        pred_candle = cs[idx]
        pred_date = pred_candle.trading_date
        same_day = [c for c in cs[idx:] if c.trading_date == pred_date]
        if len(same_day) > horizon_bars:
            entry_bar = same_day[1]
            exit_bar = same_day[horizon_bars]
            entry_px = float(entry_bar.open)
            exit_px = float(exit_bar.close)
            if entry_px <= 0 or exit_px <= 0:
                continue
            fwd_bps = ((exit_px / entry_px) - 1.0) * 10000.0
            thresh = float(p.get("neutral_threshold_bps") or 10.0)
            act_cls, act_lbl = _classify_bps(fwd_bps, thresh)
            new_outcomes.append({
                "prediction_id": pid,
                "symbol": sym,
                "model_id": p.get("model_id"),
                "bar_ts": bar_ts,
                "entry_bar_ts": iso_utc(entry_bar.timestamp_start_utc),
                "exit_bar_ts": iso_utc(exit_bar.timestamp_end_utc),
                "entry_price": round(entry_px, 6),
                "exit_price": round(exit_px, 6),
                "forward_return_bps": round(fwd_bps, 4),
                "actual_class": act_cls,
                "actual_label": act_lbl,
                "neutral_threshold_bps": thresh,
                "settled_at": iso_utc(now_utc),
                "status": "SETTLED",
            })
            settled_ids.add(pid)
        elif any(c.trading_date > pred_date for c in cs[idx + 1:]):
            new_outcomes.append({
                "prediction_id": pid,
                "symbol": sym,
                "model_id": p.get("model_id"),
                "bar_ts": bar_ts,
                "settled_at": iso_utc(now_utc),
                "status": "EXPIRED_SESSION_BOUNDARY",
            })
            settled_ids.add(pid)

    return new_outcomes


def _expected_bars(calendar: LiteUSCalendar, asof_utc: datetime) -> int:
    """Regular-session 5m bars of asof's NY day that have fully closed by asof."""
    day = asof_utc.astimezone(NY_TZ).date()
    bounds = calendar.regular_bounds(day)
    if bounds is None:
        return 0
    reg_open, reg_close = bounds
    end = min(asof_utc.astimezone(NY_TZ), reg_close)
    if end < reg_open:
        return 0
    return int((end - reg_open).total_seconds() // 60) // 5


def _compute_gaps_for_symbol(
    candles: Sequence[LiteBar],
    *,
    calendar: LiteUSCalendar,
    now_utc: datetime,
) -> Dict[str, Any]:
    """Compute today's expected vs received 5m regular-session bars, gap count, and feed lag."""
    if not candles:
        return {
            "received_bars_today": 0,
            "expected_bars_today": 0,
            "missing_bars_today": 0,
            "intraday_gaps_today": 0,
            "latest_bar_ts": None,
            "feed_lag_sec": None,
        }

    latest = candles[-1]

    today_ny = now_utc.astimezone(NY_TZ).date()
    today_bars = [c for c in candles if c.trading_date == today_ny]
    bounds = calendar.regular_bounds(today_ny)

    expected_today = 0
    first_bar_end: Optional[datetime] = None
    if bounds is not None:
        reg_open, reg_close = bounds
        first_bar_end = (reg_open + timedelta(minutes=5)).astimezone(UTC_TZ)
        now_ny = now_utc.astimezone(NY_TZ)
        if now_ny >= reg_open:
            capped_end = min(now_ny, reg_close)
            elapsed_min = max(0, int((capped_end - reg_open).total_seconds() // 60))
            expected_today = elapsed_min // 5

    # Lag of the newest *closed* bar of today's session. Before today's first bar has closed there is nothing
    # to be late (the previous session's last bar is not "stale"), so the lag is None, not hours.
    if today_bars:
        feed_lag: Optional[int] = int((now_utc - today_bars[-1].timestamp_end_utc).total_seconds())
    elif expected_today > 0 and first_bar_end is not None:
        feed_lag = int((now_utc - first_bar_end).total_seconds())
    else:
        feed_lag = None

    intraday_gaps = 0
    for i in range(1, len(today_bars)):
        if today_bars[i].timestamp_start_utc != today_bars[i - 1].timestamp_end_utc:
            intraday_gaps += 1

    received_today = len(today_bars)
    missing_today = max(0, expected_today - received_today) if expected_today > 0 else 0
    return {
        "received_bars_today": received_today,
        "expected_bars_today": expected_today,
        "missing_bars_today": missing_today,
        "intraday_gaps_today": intraday_gaps,
        "latest_bar_ts": iso_utc(latest.timestamp_start_utc),
        "latest_bar_end_ts": iso_utc(latest.timestamp_end_utc),
        "feed_lag_sec": feed_lag,
    }


def _next_cycle_utc(now_utc: datetime) -> datetime:
    """Next 5-minute boundary plus a grace period, so the bar that just ended is final at the provider."""
    sec = int(now_utc.timestamp())
    nxt = ((sec - CYCLE_GRACE_SECONDS) // CYCLE_SECONDS + 1) * CYCLE_SECONDS + CYCLE_GRACE_SECONDS
    return datetime.fromtimestamp(nxt, tz=UTC_TZ)


def experiment_id_for(model_id: str, feed_mode: str) -> str:
    return f"{model_id}|feed={feed_mode}|ledger=v{LEDGER_VERSION}"


def ensure_experiment_ledger(ml_dir: Path, experiment_id: str, *, now_utc: datetime) -> Optional[str]:
    """Start a fresh ledger when the experiment (model / feed / ledger version) changes. The old files are moved
    to archive/<timestamp>/, never deleted. Returns the archive path when an archive happened."""
    meta_path = ml_dir / "ml_experiment.json"
    meta = read_json(meta_path)
    prev = meta.get("experiment_id") if isinstance(meta, dict) else None
    if prev == experiment_id:
        return None
    existing = [f for f in LEDGER_FILES if (ml_dir / f).exists()]
    archived: Optional[str] = None
    if existing:
        dest = ml_dir / "archive" / now_utc.strftime("%Y%m%dT%H%M%SZ")
        dest.mkdir(parents=True, exist_ok=True)
        for f in existing:
            shutil.move(str(ml_dir / f), str(dest / f))
        write_json_atomic(dest / "archive_info.json", {"previous_experiment_id": prev or "v1-unversioned",
                                                       "next_experiment_id": experiment_id,
                                                       "archived_at": iso_utc(now_utc), "files": existing})
        archived = str(dest)
    write_json_atomic(meta_path, {"experiment_id": experiment_id, "started_at": iso_utc(now_utc),
                                  "previous_experiment_id": prev, "archived_to": archived})
    return archived


def _inactive_session_status(session: str) -> str:
    if session == "PRE_MARKET":
        return "PRE-MARKET"
    if session == "POST_MARKET":
        return "POST-MARKET"
    return "MARKET CLOSED"


def _next_regular_open_utc(calendar: LiteUSCalendar, now_utc: datetime) -> Optional[datetime]:
    """Return the upcoming NYSE regular-session open (09:30 ET) in UTC for today or the next trading day."""
    ny_day = now_utc.astimezone(NY_TZ).date()
    for offset in range(10):
        day = ny_day + timedelta(days=offset)
        bounds = calendar.regular_bounds(day)
        if bounds is not None and bounds[0].astimezone(UTC_TZ) > now_utc:
            return bounds[0].astimezone(UTC_TZ)
    return None


class MlShadowService:
    """Runs one or continuous shadow scoring cycles and maintains all files in trader/live/ml/."""

    def __init__(
        self,
        ml_dir: Optional[str | Path] = None,
        *,
        bars_fetcher: Optional[BarsFetcher] = None,
        alert_sender: Optional[Callable[[str, str], bool]] = None,
        registry_dir: Optional[Path] = None,
        feed_mode: Optional[str] = None,
        data_delay_minutes: Optional[int] = None,
        run_paper: bool = True,
    ) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        if bars_fetcher is None:
            self.feed_mode, feed, delay = resolve_feed_mode(feed_mode)
            self.bars_fetcher = lambda syms, s, e: default_alpaca_bars_fetcher(syms, s, e, feed=feed)
        else:
            # Injected fetchers (tests, replays) get the data as-is unless a delay is asked for explicitly.
            self.feed_mode, delay = (feed_mode or "custom"), 0
            self.bars_fetcher = bars_fetcher
        self.data_delay = timedelta(minutes=int(data_delay_minutes if data_delay_minutes is not None else delay))
        # Only the long-running service process advances the paper simulator; the API's "run dry check" does not,
        # so two processes never write the paper ledger at once.
        self.run_paper = bool(run_paper)
        self.alert_sender = alert_sender
        self.registry_dir = registry_dir
        self.calendar = LiteUSCalendar()
        self._logs: List[str] = []
        self._error_count = 0
        self._consecutive_failures = 0
        self._recent_errors: List[str] = []

        # Seed in-memory log tail / error counters from prior ml_state.json if present
        prev = read_json(self.ml_dir / "ml_state.json")
        if isinstance(prev, dict):
            self._error_count = int(prev.get("error_count") or 0)
            self._consecutive_failures = int(prev.get("consecutive_failures") or 0)
            self._logs = [str(x) for x in (prev.get("log_lines") or [])][-MAX_LOG_LINES:]
            self._recent_errors = [str(x) for x in (prev.get("recent_errors") or [])][-10:]

    def _log(self, msg: str, *, now_utc: datetime) -> None:
        line = f"[{now_utc.strftime('%Y-%m-%d %H:%M:%S')}Z] {msg}"
        self._logs.append(line)
        if len(self._logs) > MAX_LOG_LINES:
            self._logs = self._logs[-MAX_LOG_LINES:]
        self.ml_dir.mkdir(parents=True, exist_ok=True)
        with open(self.ml_dir / "ml_shadow.log", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")

    def _closed_candles(self, sym: str, raw: Optional[Sequence[Mapping[str, Any]]], data_asof: datetime) -> List[LiteBar]:
        """Regular-session bars whose 5 minutes have fully elapsed on the data clock. The provider also returns the
        bar that is still forming; scoring that one was the v1 bug (the model was trained on closed bars)."""
        candles = bars_to_lite_bars(sym, list(raw or []), calendar=self.calendar)
        return [c for c in candles if c.timestamp_end_utc <= data_asof]

    def _paper_position_symbols(self) -> set:
        if not self.run_paper:
            return set()
        st = read_json(self.ml_dir / paper_sim.PAPER_STATE_FILE)
        return {str(p.get("symbol")) for p in (st or {}).get("positions") or [] if p.get("symbol")}

    def _session_closes(self, candles_by_symbol: Mapping[str, Sequence[LiteBar]]) -> Dict[Any, Optional[datetime]]:
        out: Dict[Any, Optional[datetime]] = {}
        for cs in candles_by_symbol.values():
            for c in cs[-200:]:
                if c.trading_date not in out:
                    b = self.calendar.regular_bounds(c.trading_date)
                    out[c.trading_date] = b[1].astimezone(UTC_TZ) if b else None
        return out

    def _paper_maintenance(
        self,
        control: Mapping[str, Any],
        model_meta: Mapping[str, Any],
        experiment_id: str,
        now: datetime,
        data_asof: datetime,
        *,
        flatten_reason: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Manage open paper positions on cycles that do not score (paused, idle, kill switch): close positions
        whose horizon or session has ended, or flatten everything on request. Opens nothing."""
        if not self.run_paper:
            return None
        syms = sorted(self._paper_position_symbols())
        if not syms:
            return None
        try:
            raw = self.bars_fetcher(syms, data_asof - timedelta(days=5), data_asof)
            candles = {s: self._closed_candles(s, raw.get(s), data_asof) for s in syms}
            return paper_sim.process_cycle(
                self.ml_dir, control=control, signals=[], candles_by_symbol=candles,
                session_close_by_date=self._session_closes(candles), model_meta=model_meta,
                experiment_id=experiment_id, now_utc=now, flatten_reason=flatten_reason,
            )
        except Exception as exc:
            err_txt = f"paper maintenance: {type(exc).__name__}: {exc}"
            self._recent_errors = (self._recent_errors + [f"{iso_utc(now)} {err_txt}"])[-10:]
            self._log(err_txt, now_utc=now)
            return None

    def run_once(self, *, now_utc: Optional[datetime] = None, force_score: bool = False) -> Dict[str, Any]:
        """Execute one deterministic shadow scoring cycle and atomically write ml_state.json."""
        now = (now_utc or datetime.now(UTC_TZ)).astimezone(UTC_TZ)
        self.ml_dir.mkdir(parents=True, exist_ok=True)

        models_avail = available_model_ids(self.registry_dir)
        control = load_control(self.ml_dir, available_models=models_avail)
        model: DeployedModel = load_deployed_model(control.get("model_id"), registry_dir=self.registry_dir)

        score_now = bool(force_score or control.get("score_now"))
        if control.get("score_now"):
            # Consume one-shot score_now flag
            updated_ctl = dict(control)
            updated_ctl["score_now"] = False
            write_json_atomic(self.ml_dir / "ml_control.json", updated_ctl)
            control = updated_ctl

        experiment_id = experiment_id_for(model.model_id, self.feed_mode)
        archived_to = ensure_experiment_ledger(self.ml_dir, experiment_id, now_utc=now)
        if archived_to:
            self._log(f"New experiment {experiment_id}: previous ledger archived to {archived_to}.", now_utc=now)

        flatten_requested = bool(control.get("flatten_now"))
        if flatten_requested:
            ctl2 = dict(control)
            ctl2["flatten_now"] = False
            write_json_atomic(self.ml_dir / "ml_control.json", ctl2)
            control = ctl2

        # Market status is wall-clock; scoring follows the data clock (data_asof = now - feed delay), so with the
        # delayed SIP feed the service starts ~16 minutes after the open and finishes ~16 minutes after the close.
        data_asof = now - self.data_delay
        session = self.calendar.classify_session(now, require_verified=False)
        market_open = bool(session == "REGULAR")
        data_session = self.calendar.classify_session(data_asof, require_verified=False)
        data_active = bool(data_session == "REGULAR")
        next_open = None if market_open else _next_regular_open_utc(self.calendar, now)
        data_today = data_asof.astimezone(NY_TZ).date()
        paper_summary: Optional[Dict[str, Any]] = None
        model_meta = {"model_id": model.model_id, "run_tag": model.card.get("run_tag"),
                      "git_commit": model.card.get("git_commit")}
        existing_preds = read_jsonl(self.ml_dir / "ml_predictions.jsonl", limit=MAX_PREDICTION_HISTORY)
        existing_outcomes = read_jsonl(self.ml_dir / "ml_outcomes.jsonl", limit=MAX_OUTCOME_HISTORY)

        prev_state = read_json(self.ml_dir / "ml_state.json") or {}
        last_pred_utc = prev_state.get("last_prediction_utc")
        latest_by_sym: Dict[str, Dict[str, Any]] = dict(prev_state.get("latest_by_symbol") or {})
        rejected_rows: List[Dict[str, Any]] = list(prev_state.get("rejected_rows") or [])
        gaps_by_sym: Dict[str, Dict[str, Any]] = dict(prev_state.get("gaps_by_symbol") or {})

        cycle_errors = 0
        stop_requested = False

        if control.get("kill_switch"):
            status = "STOPPED"
            stop_requested = True
            paper_summary = self._paper_maintenance(control, model_meta, experiment_id, now, data_asof,
                                                    flatten_reason="KILL_SWITCH")
            self._log("Kill switch active — paper positions flattened, stopping ml_shadow service cleanly.", now_utc=now)
        elif control.get("paused") and not score_now:
            status = "PAUSED"
            paper_summary = self._paper_maintenance(control, model_meta, experiment_id, now, data_asof,
                                                    flatten_reason="FLATTEN_REQUESTED" if flatten_requested else None)
            self._log("Cycle skipped: paused by ml_control.json (open paper positions still managed).", now_utc=now)
        elif not data_active and not score_now:
            status = "WAITING_FOR_DATA" if market_open else _inactive_session_status(session)
            paper_summary = self._paper_maintenance(control, model_meta, experiment_id, now, data_asof,
                                                    flatten_reason="FLATTEN_REQUESTED" if flatten_requested else None)
            if market_open:
                self._log(f"Market open; waiting for the first closed bar on the {self.feed_mode} feed "
                          f"(data clock {iso_utc(data_asof)}).", now_utc=now)
            else:
                self._log(f"{status} (XNYS {session}, outside 09:30-16:00 ET) — idle heartbeat.", now_utc=now)
        else:
            enabled_syms = [s for s in control.get("enabled_symbols") or [] if s in COHORT1_SYMBOLS]
            if not enabled_syms:
                status = "PAUSED"
                self._log("No symbols enabled in ml_control.json.", now_utc=now)
            else:
                try:
                    start_utc = data_asof - timedelta(days=5)
                    fetch_syms = sorted(set(enabled_syms) | self._paper_position_symbols())
                    raw_bars_map = self.bars_fetcher(fetch_syms, start_utc, data_asof)
                    existing_ids = {str(p.get("prediction_id")) for p in existing_preds if p.get("prediction_id")}

                    new_pred_records: List[Dict[str, Any]] = []
                    candles_by_symbol: Dict[str, List[LiteBar]] = {}
                    rejected_rows = []

                    expected_today = _expected_bars(self.calendar, data_asof)
                    for sym in fetch_syms:
                        if sym not in enabled_syms:
                            candles_by_symbol[sym] = self._closed_candles(sym, raw_bars_map.get(sym), data_asof)
                    for sym in enabled_syms:
                        candles = self._closed_candles(sym, raw_bars_map.get(sym), data_asof)
                        candles_by_symbol[sym] = candles
                        gaps_by_sym[sym] = _compute_gaps_for_symbol(candles, calendar=self.calendar, now_utc=data_asof)
                        if expected_today == 0 and not score_now:
                            # Today's first bar has not closed yet: nothing to score, and not an error.
                            continue

                        last_c, feat_map, ok, rej_reasons = compute_latest_core_23_features(candles)
                        if last_c is not None and ok and not score_now and (
                            last_c.trading_date != data_today
                            or (data_asof - last_c.timestamp_end_utc).total_seconds() > HEARTBEAT_STALE_SECONDS
                        ):
                            ok, rej_reasons = False, ("STALE_BAR:latest_closed_bar_" + iso_utc(last_c.timestamp_start_utc),)
                        if last_c is None:
                            cycle_errors += 1
                            rej = {
                                "symbol": sym,
                                "bar_ts": None,
                                "status": "REJECTED",
                                "reason": ",".join(rej_reasons) or "MISSING_BAR:no_regular_session_bars",
                                "logged_at": iso_utc(now),
                                "model_id": model.model_id,
                            }
                            rejected_rows.append(rej)
                            latest_by_sym[sym] = rej
                            continue

                        bar_ts = iso_utc(last_c.timestamp_start_utc)
                        today_count = sum(1 for c in candles if c.trading_date == last_c.trading_date)
                        if (not ok and rej_reasons and today_count < SESSION_WARMUP_BARS
                                and all(str(r).startswith("WARMUP_INCOMPLETE") for r in rej_reasons)):
                            # In-session features (ret_12, realized_vol_12, ...) need ~1 hour of today's bars, so
                            # the first bars of every session cannot be scored. Expected, not an error, and not
                            # written to the prediction ledger.
                            latest_by_sym[sym] = {
                                "symbol": sym, "bar_ts": bar_ts, "status": "WARMUP",
                                "reason": f"session warmup: {today_count}/{SESSION_WARMUP_BARS} bars today",
                                "logged_at": iso_utc(now), "model_id": model.model_id,
                            }
                            continue
                        if not ok:
                            cycle_errors += 1
                            rej = {
                                "symbol": sym,
                                "bar_ts": bar_ts,
                                "status": "REJECTED",
                                "reason": ",".join(rej_reasons or ("WARMUP_INCOMPLETE",)),
                                "logged_at": iso_utc(now),
                                "model_id": model.model_id,
                            }
                            rejected_rows.append(rej)
                            latest_by_sym[sym] = rej
                            continue

                        scored = model.score_features(feat_map)
                        pid = _prediction_id(sym, bar_ts, model.model_id)
                        rec = {
                            "prediction_id": pid,
                            "symbol": sym,
                            "model_id": model.model_id,
                            "neutral_threshold_bps": model.neutral_threshold_bps,
                            "horizon_bars": model.horizon_bars,
                            "feature_schema_version": FEATURE_SCHEMA_VERSION,
                            "bar_ts": bar_ts,
                            "bar_end_ts": iso_utc(last_c.timestamp_end_utc),
                            "bar_open": float(last_c.open),
                            "bar_close": float(last_c.close),
                            "feed_lag_sec": gaps_by_sym[sym].get("feed_lag_sec"),
                            "p_up": scored["p_up"],
                            "p_down": scored["p_down"],
                            "p_neutral": scored["p_neutral"],
                            "move_prob": scored["move_prob"],
                            "pred_class": scored["pred_class"],
                            "pred_label": scored["pred_label"],
                            "confidence": scored["confidence"],
                            "top_drivers": scored["top_drivers"],
                            "z_scores": scored["z_scores"],
                            "features": feat_map,
                            "status": "SCORED",
                            "logged_at": iso_utc(now),
                            "manual_dry_run": bool(not data_active and score_now),
                            "experiment_id": experiment_id,
                            "feed_mode": self.feed_mode,
                            "data_asof_utc": iso_utc(data_asof),
                        }
                        latest_by_sym[sym] = rec
                        if pid not in existing_ids:
                            new_pred_records.append(rec)
                            existing_ids.add(pid)
                            last_pred_utc = iso_utc(now)

                    if new_pred_records or rejected_rows:
                        to_append = new_pred_records + rejected_rows
                        append_jsonl(
                            self.ml_dir / "ml_predictions.jsonl",
                            to_append,
                            max_rows=MAX_PREDICTION_HISTORY,
                        )
                        existing_preds = read_jsonl(self.ml_dir / "ml_predictions.jsonl", limit=MAX_PREDICTION_HISTORY)

                    new_outcomes = _settle_outcomes(
                        existing_preds, existing_outcomes, candles_by_symbol, horizon_bars=model.horizon_bars, now_utc=now
                    )
                    if new_outcomes:
                        append_jsonl(self.ml_dir / "ml_outcomes.jsonl", new_outcomes, max_rows=MAX_OUTCOME_HISTORY)
                        existing_outcomes = read_jsonl(self.ml_dir / "ml_outcomes.jsonl", limit=MAX_OUTCOME_HISTORY)

                    if self.run_paper:
                        signals = []
                        for rec in new_pred_records:
                            if rec.get("manual_dry_run"):
                                continue
                            sig_c = candles_by_symbol[rec["symbol"]][-1]
                            signals.append({**rec, "bar_end_dt": sig_c.timestamp_end_utc, "trading_date": sig_c.trading_date})
                        paper_summary = paper_sim.process_cycle(
                            self.ml_dir,
                            control=control,
                            signals=signals,
                            candles_by_symbol=candles_by_symbol,
                            session_close_by_date=self._session_closes(candles_by_symbol),
                            model_meta=model_meta,
                            experiment_id=experiment_id,
                            now_utc=now,
                            flatten_reason="FLATTEN_REQUESTED" if flatten_requested else None,
                        )

                    self._consecutive_failures = 0
                    self._error_count += cycle_errors
                    status = "RUNNING" if data_active else _inactive_session_status(session)
                    warming = sum(1 for v in latest_by_sym.values() if v.get("status") == "WARMUP" and v.get("logged_at") == iso_utc(now))
                    self._log(
                        f"Cycle done ({status}): {len(enabled_syms) - len(rejected_rows) - warming}/{len(enabled_syms)} scored, "
                        f"{warming} in session warmup, "
                        f"{len(new_pred_records)} new predictions, {len(new_outcomes)} settled outcomes, {len(rejected_rows)} rejected.",
                        now_utc=now,
                    )
                except Exception as exc:
                    cycle_errors += 1
                    self._error_count += 1
                    self._consecutive_failures += 1
                    err_txt = f"{type(exc).__name__}: {exc}"
                    self._recent_errors = (self._recent_errors + [f"{iso_utc(now)} {err_txt}"])[-10:]
                    status = "ERROR"
                    self._log(f"Cycle failed: {err_txt}", now_utc=now)

        # Compute feed lag & drift & scorecard for ml_state.json
        lags = [
            int(v["feed_lag_sec"])
            for v in gaps_by_sym.values()
            if isinstance(v.get("feed_lag_sec"), (int, float))
        ]
        max_lag = max(lags) if lags else None
        feed_stale = bool(data_active and max_lag is not None and max_lag > HEARTBEAT_STALE_SECONDS)
        if paper_summary is None:
            paper_summary = paper_sim.summarize(self.ml_dir, experiment_id=experiment_id, now_utc=now)

        scorecard = compute_scorecard(existing_preds, existing_outcomes, model_card=model.card, now_utc=now)
        drift = compute_feature_drift_psi(existing_preds, model)

        state = {
            "schema_version": "1.0.0",
            "status": status,
            "session": session,
            "market_open": market_open,
            "next_regular_open_utc": iso_utc(next_open) if next_open is not None else None,
            "shadow_only_locked": True,
            "experiment_id": experiment_id,
            "ledger_version": LEDGER_VERSION,
            "feed_mode": self.feed_mode,
            "data_delay_minutes": int(self.data_delay.total_seconds() // 60),
            "data_asof_utc": iso_utc(data_asof),
            "data_session": data_session,
            "heartbeat_utc": iso_utc(now),
            "last_prediction_utc": last_pred_utc,
            "next_expected_utc": iso_utc(_next_cycle_utc(now)),
            "max_feed_lag_sec": max_lag,
            "feed_stale": feed_stale,
            "confirmed_control": control,
            "model": {
                "model_id": model.model_id,
                "display_name": model.display_name,
                "run_tag": model.card.get("run_tag"),
                "git_commit": model.card.get("git_commit"),
                "training_date_utc": model.card.get("training_date_utc"),
                "neutral_threshold_bps": model.neutral_threshold_bps,
                "registered_as_production_model": False,
            },
            "error_count": self._error_count,
            "cycle_error_count": cycle_errors,
            "consecutive_failures": self._consecutive_failures,
            "recent_errors": self._recent_errors,
            "log_lines": self._logs[-MAX_LOG_LINES:],
            "latest_by_symbol": latest_by_sym,
            "rejected_rows": rejected_rows,
            "gaps_by_symbol": gaps_by_sym,
            "scorecard_summary": scorecard,
            "drift_summary": drift,
            "paper_summary": paper_summary,
            "stop_requested": stop_requested,
        }
        write_json_atomic(self.ml_dir / "ml_state.json", state)

        evaluate_and_dispatch_alerts(
            self.ml_dir,
            state=state,
            scorecard=scorecard,
            drift=drift,
            now_epoch=now.timestamp(),
            sender=self.alert_sender,
        )
        return state

    def run_loop(self, *, max_cycles: Optional[int] = None) -> None:
        """Continuous 5-minute foreground/daemon loop honoring kill_switch immediately."""
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            st = self.run_once()
            cycles += 1
            if st.get("stop_requested") or (max_cycles is not None and cycles >= max_cycles):
                break
            # Sleep until the next 5-minute boundary + grace (bars are final by then), waking every 5 s so
            # kill_switch / score_now / flatten_now react promptly.
            deadline = _next_cycle_utc(datetime.now(UTC_TZ)).timestamp()
            while time.time() < deadline:
                ctl = load_control(self.ml_dir)
                if ctl.get("kill_switch"):
                    self.run_once()
                    return
                if ctl.get("score_now") or ctl.get("flatten_now"):
                    break
                time.sleep(min(5.0, max(0.2, deadline - time.time())))

