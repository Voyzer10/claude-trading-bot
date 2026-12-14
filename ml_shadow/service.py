"""Live/offline shadow scoring service: bar fetching, feature extraction, inference, t+12 outcome settlement, and drift."""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .alerts_ml import evaluate_and_dispatch_alerts
from .config import (
    COHORT1_SYMBOLS,
    CORE_23_FEATURES,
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
NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc

BarsFetcher = Callable[[Sequence[str], datetime, datetime], Dict[str, List[Dict[str, Any]]]]


def default_alpaca_bars_fetcher(
    symbols: Sequence[str],
    start_utc: datetime,
    end_utc: datetime,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch raw 5Min IEX bars through alpaca.py (strictly paper-key + rate-gate protected)."""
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
            "feed": alpaca.FEED,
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
    feed_lag = max(0, int((now_utc - latest.timestamp_end_utc).total_seconds()))

    today_ny = now_utc.astimezone(NY_TZ).date()
    today_bars = [c for c in candles if c.trading_date == today_ny]
    bounds = calendar.regular_bounds(today_ny)

    expected_today = 0
    if bounds is not None:
        reg_open, reg_close = bounds
        now_ny = now_utc.astimezone(NY_TZ)
        if now_ny >= reg_open:
            capped_end = min(now_ny, reg_close)
            elapsed_min = max(0, int((capped_end - reg_open).total_seconds() // 60))
            expected_today = elapsed_min // 5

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
    sec = int(now_utc.timestamp())
    nxt = ((sec // CYCLE_SECONDS) + 1) * CYCLE_SECONDS + 3
    return datetime.fromtimestamp(nxt, tz=UTC_TZ)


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
    ) -> None:
        self.ml_dir = get_ml_dir(ml_dir)
        self.bars_fetcher = bars_fetcher or default_alpaca_bars_fetcher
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

        session = self.calendar.classify_session(now, require_verified=False)
        market_open = bool(session == "REGULAR")
        next_open = None if market_open else _next_regular_open_utc(self.calendar, now)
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
            self._log("Kill switch active — stopping ml_shadow service cleanly.", now_utc=now)
        elif control.get("paused") and not score_now:
            status = "PAUSED"
            self._log("Cycle skipped: paused by ml_control.json.", now_utc=now)
        elif not market_open and not score_now:
            status = _inactive_session_status(session)
            self._log(f"{status} (XNYS {session}, outside 09:30-16:00 ET) — idle heartbeat.", now_utc=now)
        else:
            enabled_syms = [s for s in control.get("enabled_symbols") or [] if s in COHORT1_SYMBOLS]
            if not enabled_syms:
                status = "PAUSED"
                self._log("No symbols enabled in ml_control.json.", now_utc=now)
            else:
                try:
                    start_utc = now - timedelta(days=5)
                    raw_bars_map = self.bars_fetcher(enabled_syms, start_utc, now)
                    existing_ids = {str(p.get("prediction_id")) for p in existing_preds if p.get("prediction_id")}

                    new_pred_records: List[Dict[str, Any]] = []
                    candles_by_symbol: Dict[str, List[LiteBar]] = {}
                    rejected_rows = []

                    for sym in enabled_syms:
                        candles = bars_to_lite_bars(sym, raw_bars_map.get(sym) or [], calendar=self.calendar)
                        candles_by_symbol[sym] = candles
                        gaps_by_sym[sym] = _compute_gaps_for_symbol(candles, calendar=self.calendar, now_utc=now)

                        last_c, feat_map, ok, rej_reasons = compute_latest_core_23_features(candles)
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
                            "manual_dry_run": bool(not market_open and score_now),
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

                    self._consecutive_failures = 0
                    self._error_count += cycle_errors
                    status = "RUNNING" if market_open else _inactive_session_status(session)
                    self._log(
                        f"Cycle done ({status}): {len(enabled_syms) - len(rejected_rows)}/{len(enabled_syms)} scored, "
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
        feed_stale = bool(market_open and max_lag is not None and max_lag > HEARTBEAT_STALE_SECONDS)

        scorecard = compute_scorecard(existing_preds, existing_outcomes, model_card=model.card, now_utc=now)
        drift = compute_feature_drift_psi(existing_preds, model)

        state = {
            "schema_version": "1.0.0",
            "status": status,
            "session": session,
            "market_open": market_open,
            "next_regular_open_utc": iso_utc(next_open) if next_open is not None else None,
            "shadow_only_locked": True,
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
            # Sleep cleanly in 5-second increments so kill_switch / score_now reacts promptly
            deadline = time.time() + CYCLE_SECONDS
            while time.time() < deadline:
                ctl = load_control(self.ml_dir)
                if ctl.get("kill_switch"):
                    self.run_once()
                    return
                if ctl.get("score_now"):
                    break
                time.sleep(min(5.0, max(0.2, deadline - time.time())))

