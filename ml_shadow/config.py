"""Configuration, path layout, and fail-closed shadow-only lock for ml_shadow."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent

COHORT1_SYMBOLS: Tuple[str, ...] = (
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD",
    "JPM", "V", "MA", "UNH", "HD", "PG", "JNJ", "XOM", "WMT", "BAC",
)

CORE_23_FEATURES: Tuple[str, ...] = (
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "hl_range_pct",
    "body_ratio",
    "upper_wick_ratio",
    "lower_wick_ratio",
    "close_pos_in_bar",
    "rel_volume_20",
    "vol_delta_ratio",
    "vwap_dev",
    "atr_14_pct",
    "realized_vol_12",
    "bb_zscore_20",
    "bb_bandwidth_20",
    "ema_9_21_spread",
    "ema_21_50_spread",
    "rsi_14",
    "macd_hist",
    "smc_bos_choch",
    "smc_liq_sweep",
    "smc_fvg",
)

IEX_VS_SIP_FEATURES = frozenset({"rel_volume_20", "vol_delta_ratio"})

# Fail-closed broker lock: nothing in ml_shadow can reach a broker or send an order. The owner-approved internal
# paper simulator (ml_shadow/paper_sim.py, controlled through the "paper" control block) only writes simulated
# fills to local ledgers. Real or broker-paper order execution would still need a code change and a PR.
SHADOW_ONLY_LOCK = True
FORBIDDEN_CONTROL_KEYS = frozenset({
    "trade",
    "auto_trade",
    "auto_buy",
    "paper_trade",
    "live_trade",
    "allow_trade",
    "enable_trading",
    "order_execution",
})

DEFAULT_MODEL_ID = "exploratory_v1_10bps"
CYCLE_SECONDS = 300
# Seconds after a 5m boundary before a cycle runs, so the bar that just ended is final at the provider.
CYCLE_GRACE_SECONDS = 20

# Internal paper simulator defaults and hard bounds (dashboard edits are clamped to these).
PAPER_POLICY_VERSION = "ml-paper-policy-v1"
DEFAULT_PAPER: Dict[str, Any] = {
    "enabled": True,
    "min_confidence": 0.40,          # trade only when the predicted class probability is at least this
    "allow_short": True,             # DOWN predictions open simulated shorts
    "max_open_positions": 5,
    "max_trades_per_day": 20,
    "daily_loss_cap_bps": 300.0,     # stop opening new trades once today's closed net bps sum <= -cap
    "notional_usd": 10000.0,         # simulated size per trade
    "cost_bps_round_trip": 4.0,      # spread + slippage, same hurdle as the model card backtest
}
PAPER_BOUNDS: Dict[str, Tuple[float, float]] = {
    "min_confidence": (0.0, 1.0),
    "max_open_positions": (0, 20),
    "max_trades_per_day": (0, 200),
    "daily_loss_cap_bps": (0.0, 5000.0),
    "notional_usd": (100.0, 1_000_000.0),
    "cost_bps_round_trip": (0.0, 100.0),
}
_PAPER_INT_KEYS = frozenset({"max_open_positions", "max_trades_per_day"})
_PAPER_BOOL_KEYS = frozenset({"enabled", "allow_short"})
HEARTBEAT_STALE_SECONDS = 600
MAX_LOG_LINES = 20
MAX_PREDICTION_HISTORY = 2000
MAX_OUTCOME_HISTORY = 2000
MAX_AUDIT_HISTORY = 500


class ShadowLockViolation(PermissionError):
    """Raised when a caller attempts to disable shadow-only lock or inject trading flags."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    val = (dt or utc_now()).astimezone(timezone.utc)
    return val.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_ml_dir(ml_dir: Optional[str | Path] = None) -> Path:
    if ml_dir is not None:
        return Path(ml_dir)
    env_dir = os.environ.get("ML_SHADOW_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return ROOT_DIR / "trader" / "live" / "ml"


def default_control(default_model_id: str = DEFAULT_MODEL_ID) -> Dict[str, Any]:
    return {
        "paused": False,
        "kill_switch": False,
        "model_id": default_model_id,
        "enabled_symbols": list(COHORT1_SYMBOLS),
        "score_now": False,
        "flatten_now": False,
        "paper": dict(DEFAULT_PAPER),
        "shadow_only": True,
        "updated_at": None,
        "updated_by": "default",
    }


def _clean_paper(raw: Any, base: Mapping[str, Any], *, strict: bool) -> Dict[str, Any]:
    """Merge a paper-policy patch onto ``base``. strict=True raises ValueError on unknown keys / bad values
    (dashboard edits); strict=False silently keeps base values (reading a possibly hand-edited file)."""
    out = dict(base)
    if raw is None:
        return out
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError("paper must be a JSON object")
        return out
    for k, v in raw.items():
        if k not in DEFAULT_PAPER:
            if strict:
                raise ValueError(f"Unknown paper setting {k!r}; allowed: {sorted(DEFAULT_PAPER)}")
            continue
        try:
            if k in _PAPER_BOOL_KEYS:
                if not isinstance(v, bool):
                    raise ValueError(f"paper.{k} must be true or false")
                out[k] = v
                continue
            num = float(v)
            if num != num or num in (float("inf"), float("-inf")):
                raise ValueError(f"paper.{k} must be a finite number")
            lo, hi = PAPER_BOUNDS[k]
            if not lo <= num <= hi:
                raise ValueError(f"paper.{k}={num} is outside the allowed range [{lo}, {hi}]")
            out[k] = int(num) if k in _PAPER_INT_KEYS else num
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(str(exc)) from None
    return out


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_jsonl(path: Path, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    if limit is not None and limit > 0 and len(rows) > limit:
        return rows[-limit:]
    return rows


def append_jsonl(path: Path, records: Sequence[Mapping[str, Any]], *, max_rows: Optional[int] = None) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if max_rows is None:
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            for rec in records:
                fh.write(json.dumps(dict(rec), separators=(",", ":"), ensure_ascii=False))
                fh.write("\n")
        return

    existing = read_jsonl(path)
    combined = existing + [dict(r) for r in records]
    if len(combined) > max_rows:
        combined = combined[-max_rows:]
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for rec in combined:
                fh.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False))
                fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_control(ml_dir: Path, *, available_models: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    path = ml_dir / "ml_control.json"
    cfg = default_control()
    raw = read_json(path)
    if isinstance(raw, dict):
        if "paused" in raw:
            cfg["paused"] = bool(raw["paused"])
        if "kill_switch" in raw:
            cfg["kill_switch"] = bool(raw["kill_switch"])
        if "score_now" in raw:
            cfg["score_now"] = bool(raw["score_now"])
        if "flatten_now" in raw:
            cfg["flatten_now"] = bool(raw["flatten_now"])
        cfg["paper"] = _clean_paper(raw.get("paper"), DEFAULT_PAPER, strict=False)
        if isinstance(raw.get("model_id"), str) and raw["model_id"].strip():
            mid = raw["model_id"].strip()
            if available_models is None or mid in available_models:
                cfg["model_id"] = mid
        if isinstance(raw.get("enabled_symbols"), list):
            allowed = set(COHORT1_SYMBOLS)
            syms = [str(s).upper() for s in raw["enabled_symbols"] if str(s).upper() in allowed]
            # Preserve canonical order, deduplicated
            seen = set()
            ordered = []
            for s in syms:
                if s not in seen:
                    seen.add(s)
                    ordered.append(s)
            cfg["enabled_symbols"] = ordered
        if "updated_at" in raw:
            cfg["updated_at"] = raw["updated_at"]
        if "updated_by" in raw:
            cfg["updated_by"] = raw["updated_by"]
    cfg["shadow_only"] = True
    return cfg


def apply_control_update(
    ml_dir: Path,
    patch: Mapping[str, Any],
    *,
    available_models: Sequence[str],
    actor: str = "dashboard",
    note: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Validate and apply a control change, enforcing shadow-only lock and appending an audit log entry."""
    if not isinstance(patch, Mapping):
        raise ValueError("control update body must be a JSON object")

    for k in patch:
        if str(k).lower() in FORBIDDEN_CONTROL_KEYS:
            raise ShadowLockViolation(
                f"Shadow-only lock active: control key {k!r} is permanently disabled; moving to trading requires a code PR."
            )
    if "shadow_only" in patch and patch["shadow_only"] is not True:
        raise ShadowLockViolation(
            "Shadow-only lock active: shadow_only cannot be set to false from the dashboard."
        )

    before = load_control(ml_dir, available_models=available_models)
    after = dict(before)

    if "paused" in patch:
        after["paused"] = bool(patch["paused"])
    if "kill_switch" in patch:
        after["kill_switch"] = bool(patch["kill_switch"])
        if after["kill_switch"]:
            after["paused"] = True
    if "score_now" in patch:
        after["score_now"] = bool(patch["score_now"])
    if "flatten_now" in patch:
        after["flatten_now"] = bool(patch["flatten_now"])
    if "paper" in patch:
        after["paper"] = _clean_paper(patch["paper"], before.get("paper") or DEFAULT_PAPER, strict=True)
    if "model_id" in patch:
        mid = str(patch["model_id"] or "").strip()
        if mid not in available_models:
            raise ValueError(f"Unknown model_id {mid!r}; deployed models: {list(available_models)}")
        after["model_id"] = mid
    if "enabled_symbols" in patch:
        raw_syms = patch["enabled_symbols"]
        if not isinstance(raw_syms, list):
            raise ValueError("enabled_symbols must be a list of ticker symbols")
        allowed = set(COHORT1_SYMBOLS)
        cleaned: List[str] = []
        seen = set()
        for item in raw_syms:
            sym = str(item).strip().upper()
            if sym not in allowed:
                raise ValueError(f"Unsupported symbol {sym!r}; allowed Cohort 1 symbols: {list(COHORT1_SYMBOLS)}")
            if sym not in seen:
                seen.add(sym)
                cleaned.append(sym)
        after["enabled_symbols"] = cleaned

    ts = iso_utc()
    after["shadow_only"] = True
    after["updated_at"] = ts
    after["updated_by"] = actor

    write_json_atomic(ml_dir / "ml_control.json", after)

    changed_fields: Dict[str, Dict[str, Any]] = {}
    for field in ("paused", "kill_switch", "model_id", "enabled_symbols", "score_now", "flatten_now", "paper"):
        if before.get(field) != after.get(field):
            changed_fields[field] = {"before": before.get(field), "after": after.get(field)}

    audit_entry = {
        "ts": ts,
        "actor": actor,
        "action": _describe_action(changed_fields),
        "changes": changed_fields,
        "note": str(note or "")[:240],
        "shadow_only": True,
    }
    append_jsonl(ml_dir / "ml_audit.jsonl", [audit_entry], max_rows=MAX_AUDIT_HISTORY)
    return after, audit_entry


def _describe_action(changes: Mapping[str, Any]) -> str:
    if not changes:
        return "noop"
    if "kill_switch" in changes:
        return "kill_switch_on" if changes["kill_switch"]["after"] else "kill_switch_cleared"
    if "model_id" in changes:
        return f"switch_model:{changes['model_id']['after']}"
    if "paused" in changes:
        return "pause_predictions" if changes["paused"]["after"] else "resume_predictions"
    if "flatten_now" in changes and changes["flatten_now"]["after"]:
        return "paper_flatten_all"
    if "paper" in changes:
        b, a = changes["paper"]["before"] or {}, changes["paper"]["after"] or {}
        diff = sorted(k for k in a if b.get(k) != a.get(k))
        return "paper_policy:" + ",".join(diff)
    if "enabled_symbols" in changes:
        return f"update_symbols:{len(changes['enabled_symbols']['after'])}"
    if "score_now" in changes:
        return "trigger_score_now"
    return ",".join(sorted(changes))

