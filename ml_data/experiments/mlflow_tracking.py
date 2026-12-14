"""V6 MLflow tracking adapter (local tracking server, SQLite metadata, local filesystem artifacts).

Design rules
------------
* MLflow is imported lazily (``_mlflow()``); importing this module does not import MLflow.
* Only loopback tracking URIs are accepted (127.0.0.1 / localhost / ::1), never credentials in the URI.
* Two modes: tracking DISABLED for ordinary pipeline work (every call is a no-op, nothing touches the network), and
  REQUIRED for official research runs: an unavailable server, a failed write, or a run that does not pass the
  completeness check raises and the run is never marked ``tracking_status=COMPLETE``. There is no fallback store.
* A run counts as complete only when it carries ``tracking_status=COMPLETE``; that tag is written LAST, after the
  completeness verification, so a crash at any earlier point leaves an incomplete (RUNNING or FAILED) run.
* Parameters are immutable: re-logging a key with a different value raises ``ParamConflictError``.
* Metrics must be finite real numbers with MLflow-valid names; NaN / +-inf are rejected, never coerced.
* Secret-looking keys or values are redacted before anything is sent; artifact files containing secrets are refused.
* No autologging and no model registration are enabled by this module.

CLI (``python -m ml_data.experiments.mlflow_tracking``): ``doctor``, ``serve``, ``smoke``, ``verify-run``.
"""
from __future__ import annotations

import argparse
import json
import math
import numbers
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .lineage import REPO_ROOT, RunLineage, sha256_file

UTC = timezone.utc
ADAPTER_VERSION = "v6-mlflow-adapter-v1"
PINNED_MLFLOW_VERSION = "3.18.0"
DEFAULT_PORT = 5001
DEFAULT_TRACKING_URI = f"http://127.0.0.1:{DEFAULT_PORT}"
DEFAULT_EXPERIMENT = "V6_MetaLabel_Cohort1"
DEFAULT_STORAGE_ROOT = REPO_ROOT / "local_market_data" / "mlflow_tracking"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
EXPERIMENT_NAMES = ("V6_MetaLabel_Cohort1", "V6_MetaLabel_Cohort2", "V6_Regime_Model", "V6_Vision_Model",
                    "V6_Outcome_Model", "V6_Fusion_Model")
_EXPERIMENT_RE = re.compile(r"^V6_[A-Za-z0-9_]{1,120}$")

# ---- run purposes / tags
RUN_PURPOSE_RESEARCH = "research"
RUN_PURPOSE_SMOKE = "integration_smoke_test"
SMOKE_DATASET_TYPE = "synthetic_smoke_only"
# historical scanner/execution simulations (no model is trained; results are not model results)
_SIMULATION_PURPOSE_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*_execution_simulation$")
SIMULATION_REQUIRED_TAGS = {"model_training": "false", "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT",
                            "experiment_type": "HistoricalScannerSimulation"}
REQUIRED_PARENT_TAGS = ("project", "phase", "experiment_type", "model_type", "dataset_id", "validation_type",
                        "run_purpose")
TAG_STATUS = "tracking_status"
LINEAGE_PARAM = "lineage.contract_version"
LINEAGE_ARTIFACT = "lineage/run_lineage.json"
STATUS_RUNNING, STATUS_COMPLETE, STATUS_FAILED = "RUNNING", "COMPLETE", "FAILED"

# ---- metric vocabulary (names only; this module never computes values)
TRADING_METRICS = ("gross_r", "net_r", "net_expectancy_r", "profit_factor", "max_drawdown_r", "win_rate", "avg_win_r",
                   "avg_loss_r", "trade_count", "selection_rate", "spread_cost_r", "slippage_cost_r")
ML_QUALITY_METRICS = ("log_loss", "brier_score", "precision", "recall", "f1", "ece", "calibration_slope",
                      "calibration_intercept", "confusion_tp", "confusion_fp", "confusion_tn", "confusion_fn")
_METRIC_NAME_RE = re.compile(r"^[A-Za-z0-9_\-. /]{1,250}$")
MAX_PARAM_VALUE_LEN = 6000
MAX_TAG_VALUE_LEN = 8000

# ---- secret redaction
REDACTED = "[REDACTED]"
_SECRET_KEY_RE = re.compile(r"(passw(or)?d|passwd|secret|token|api[_\-.]?key|apikey|credential|private[_\-.]?key|"
                            r"authori[sz]ation|bearer|cookie|session[_\-.]?id|user[_\-.]?agent)", re.I)
_SECRET_VALUE_RES = (
    re.compile(r"\b(?:PK|AK|CK|SK)[A-Z0-9]{16,}\b"),                 # Alpaca-style key ids
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),                        # generic sk- API keys
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}\b"),  # JWT
    re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@]+:[^/\s@]+@"),  # credentials embedded in URLs
    re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),  # e-mail addresses (private identity)
    re.compile(r"\b(?:ghp|gho|github_pat)_[A-Za-z0-9_]{20,}\b"),
)


class TrackingError(RuntimeError):
    """Base class for tracking failures."""


class TrackingConfigError(TrackingError):
    """Invalid or unsafe tracking configuration."""


class TrackingUnavailableError(TrackingError):
    """The tracking server could not be reached (official runs must not proceed untracked)."""


class TrackingIncompleteError(TrackingError):
    """A run could not be fully recorded or failed its completeness verification."""


class ParamConflictError(TrackingError):
    """An immutable run parameter was re-logged with a different value."""


class MetricValidationError(TrackingError):
    """Metric name or value is invalid (non-numeric, NaN, infinite, bad name or step)."""


class SecretInTrackingDataError(TrackingError):
    """An artifact file contains secret-looking content and was refused."""


# =============================================================================================== settings
def _truthy(v: Optional[str]) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class TrackingSettings:
    tracking_uri: str = DEFAULT_TRACKING_URI
    experiment_name: str = DEFAULT_EXPERIMENT
    enabled: bool = False
    timeout_s: float = 5.0
    retries: int = 3
    storage_root: Path = DEFAULT_STORAGE_ROOT

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "TrackingSettings":
        e = os.environ if env is None else env
        return cls(tracking_uri=(e.get("MLFLOW_TRACKING_URI") or DEFAULT_TRACKING_URI).strip(),
                   experiment_name=(e.get("MLFLOW_EXPERIMENT_NAME") or DEFAULT_EXPERIMENT).strip(),
                   enabled=_truthy(e.get("MLFLOW_ENABLED")),
                   timeout_s=float(e.get("MLFLOW_HEALTH_TIMEOUT_S") or 5.0),
                   retries=int(e.get("MLFLOW_HEALTH_RETRIES") or 3),
                   storage_root=Path(e.get("MLFLOW_STORAGE_ROOT") or DEFAULT_STORAGE_ROOT)).validate()

    def validate(self) -> "TrackingSettings":
        validate_tracking_uri(self.tracking_uri)
        validate_experiment_name(self.experiment_name)
        if self.timeout_s <= 0 or not (0 <= self.retries <= 10):
            raise TrackingConfigError("timeout_s must be > 0 and retries in 0..10")
        return self

    @property
    def port(self) -> int:
        return urlparse(self.tracking_uri).port or DEFAULT_PORT


def validate_tracking_uri(uri: str) -> str:
    u = urlparse(uri)
    if u.scheme not in ("http", "https"):
        raise TrackingConfigError(f"tracking URI must be http(s)://<loopback>:<port>, got scheme {u.scheme!r}")
    if u.username or u.password or "@" in (u.netloc or ""):
        raise TrackingConfigError("tracking URI must not embed credentials")
    if (u.hostname or "") not in LOOPBACK_HOSTS:
        raise TrackingConfigError(f"tracking URI host must be loopback ({sorted(LOOPBACK_HOSTS)}), got {u.hostname!r}")
    if u.path not in ("", "/") or u.query or u.fragment:
        raise TrackingConfigError("tracking URI must not carry a path, query or fragment")
    return uri


def validate_experiment_name(name: str) -> str:
    if not _EXPERIMENT_RE.match(name or ""):
        raise TrackingConfigError(f"experiment name must match {_EXPERIMENT_RE.pattern}, got {name!r}")
    return name


# =============================================================================================== redaction
def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key or ""))


def contains_secret(text: str) -> bool:
    return any(r.search(text or "") for r in _SECRET_VALUE_RES)


def redact_value(key: str, value: Any) -> Any:
    if _is_secret_key(key):
        return REDACTED
    if isinstance(value, str):
        out = value
        for r in _SECRET_VALUE_RES:
            out = r.sub(REDACTED, out)
        return out
    return value


def redact(obj: Any, key: str = "") -> Any:
    """Recursively redact a JSON-like object (dict keys that look secret, secret-looking string values)."""
    if isinstance(obj, Mapping):
        return {k: (REDACTED if _is_secret_key(str(k)) else redact(v, str(k))) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v, key) for v in obj]
    return redact_value(key, obj)


# =============================================================================================== validation
def flatten_params(params: Mapping[str, Any], prefix: str = "") -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in params.items():
        key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, Mapping):
            out.update(flatten_params(v, key))
            continue
        if isinstance(v, (list, tuple)):
            s = json.dumps(list(v), sort_keys=True, default=str)
        elif isinstance(v, bool) or v is None:
            s = json.dumps(v)
        elif isinstance(v, float) and not math.isfinite(v):
            raise TrackingError(f"param {key!r} is non-finite; parameters must be finite or strings")
        else:
            s = str(v)
        out[key] = s
    return out


def validate_metric(name: str, value: Any, step: int = 0) -> float:
    if not isinstance(name, str) or not _METRIC_NAME_RE.match(name) or ".." in name or name.startswith("/"):
        raise MetricValidationError(f"invalid metric name {name!r}")
    if isinstance(value, bool) or not isinstance(value, numbers.Real):  # numpy scalars register as numbers.Real
        raise MetricValidationError(f"metric {name!r} must be a real number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise MetricValidationError(f"metric {name!r} is non-finite ({f}); NaN/inf are rejected, never coerced")
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        raise MetricValidationError(f"metric {name!r} step must be a non-negative int")
    return f


def build_run_name(model_type: str, dataset_version: str, fold_id: str, when: Optional[datetime] = None) -> str:
    ts = (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    parts = [re.sub(r"[^A-Za-z0-9.\-]+", "-", p).strip("-") or "na" for p in (model_type, dataset_version, fold_id)]
    return "_".join(parts + [ts])


def validate_parent_tags(tags: Mapping[str, str]) -> None:
    missing = [t for t in REQUIRED_PARENT_TAGS if not str(tags.get(t, "")).strip()]
    if missing:
        raise TrackingConfigError(f"parent run is missing required tags: {missing}")
    if tags.get("project") != "V6":
        raise TrackingConfigError("tag project must be 'V6'")
    purpose = tags["run_purpose"]
    if purpose == RUN_PURPOSE_SMOKE:
        if tags.get("dataset_type") != SMOKE_DATASET_TYPE:
            raise TrackingConfigError(f"smoke runs must carry dataset_type={SMOKE_DATASET_TYPE}")
    elif purpose == RUN_PURPOSE_RESEARCH:
        if tags.get("dataset_type") == SMOKE_DATASET_TYPE:
            raise TrackingConfigError("a research run cannot use the synthetic smoke dataset")
    elif _SIMULATION_PURPOSE_RE.match(purpose):
        bad = {k: tags.get(k) for k, v in SIMULATION_REQUIRED_TAGS.items() if tags.get(k) != v}
        if bad:
            raise TrackingConfigError(f"execution-simulation runs must carry {SIMULATION_REQUIRED_TAGS}; got {bad}")
        if tags.get("dataset_type") in (None, "", SMOKE_DATASET_TYPE):
            raise TrackingConfigError("an execution-simulation run needs a real historical dataset_type")
    else:
        raise TrackingConfigError(f"run_purpose must be {RUN_PURPOSE_RESEARCH!r}, {RUN_PURPOSE_SMOKE!r} or "
                                  "'<scope>_execution_simulation'")


# =============================================================================================== mlflow access
def _mlflow():
    """Lazy MLflow import with telemetry and agent hints disabled (nothing leaves this machine)."""
    os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")
    os.environ.setdefault("DO_NOT_TRACK", "true")
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
    # MLflow prints emoji run URLs on run end; that crashes on non-UTF-8 consoles (cp1252), so URL printing is off.
    os.environ.setdefault("MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT", "true")
    os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "2")
    os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "30")
    import mlflow  # noqa: PLC0415

    return mlflow


def check_server(uri: str, *, timeout_s: float = 5.0, retries: int = 3, sleep: Callable[[float], None] = time.sleep,
                 get: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """GET {uri}/health with bounded retries (exponential backoff). Raises TrackingUnavailableError."""
    validate_tracking_uri(uri)
    if get is None:
        import requests

        get = requests.get
    last = ""
    for attempt in range(retries + 1):
        try:
            r = get(uri.rstrip("/") + "/health", timeout=timeout_s)
            if getattr(r, "status_code", None) == 200:
                ver = None
                try:
                    v = get(uri.rstrip("/") + "/version", timeout=timeout_s)
                    ver = v.text.strip() if getattr(v, "status_code", None) == 200 else None
                except Exception:  # noqa: BLE001 - version is informative only
                    ver = None
                return {"ok": True, "uri": uri, "attempts": attempt + 1, "server_version": ver}
            last = f"HTTP {getattr(r, 'status_code', '?')}"
        except Exception as exc:  # noqa: BLE001 - any transport error means unavailable
            last = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            sleep(min(0.5 * (2 ** attempt), 8.0))
    raise TrackingUnavailableError(f"MLflow tracking server unavailable at {uri} after {retries + 1} attempts ({last})")


@dataclass
class RunHandle:
    """A live run. ``run_id`` is None for a disabled (no-op) tracker."""

    tracker: "ExperimentTracker"
    run_id: Optional[str]
    run_name: str
    parent_run_id: Optional[str] = None
    artifacts: Dict[str, str] = field(default_factory=dict)  # artifact path -> sha256 of uploaded bytes
    children: List[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.run_id is not None

    def log_params(self, params: Mapping[str, Any]) -> None:
        self.tracker.log_params(self, params)

    def log_metric(self, name: str, value: Any, step: int = 0) -> None:
        self.tracker.log_metrics(self, {name: value}, step=step)

    def log_metrics(self, metrics: Mapping[str, Any], step: int = 0) -> None:
        self.tracker.log_metrics(self, metrics, step=step)

    def set_tags(self, tags: Mapping[str, Any]) -> None:
        self.tracker.set_tags(self, tags)

    def log_dict(self, obj: Any, artifact_file: str) -> Optional[str]:
        return self.tracker.log_dict(self, obj, artifact_file)

    def log_artifact(self, local_path: Path, artifact_dir: Optional[str] = None) -> Optional[str]:
        return self.tracker.log_artifact(self, local_path, artifact_dir)

    def log_lineage(self, lineage: RunLineage) -> None:
        self.tracker.log_lineage(self, lineage)


class ExperimentTracker:
    """Adapter around ``mlflow.tracking.MlflowClient`` (explicit tracking URI, no global fluent state)."""

    def __init__(self, settings: TrackingSettings, *, required: bool, client: Any = None,
                 health: Optional[Callable[..., Dict[str, Any]]] = None) -> None:
        """``required`` has NO default on purpose: every caller states whether tracking is mandatory.
        Official research/evaluation runs pass ``required=True`` (fail closed); only tests and diagnostics may pass
        ``required=False`` (then, and only then, a disabled tracker is a deliberate no-op)."""
        if not isinstance(required, bool):
            raise TrackingConfigError("required must be an explicit bool")
        settings.validate()
        if required and not settings.enabled:
            raise TrackingConfigError("official research runs require tracking: set MLFLOW_ENABLED=true and start the "
                                      "local server (scripts/mlflow/start_mlflow.ps1)")
        self.settings = settings
        self.required = required
        self._client = client
        self._health = health or check_server
        self._experiment_id: Optional[str] = None

    @classmethod
    def from_env(cls, *, required: bool) -> "ExperimentTracker":
        return cls(TrackingSettings.from_env(), required=required)

    @classmethod
    def official(cls, settings: Optional[TrackingSettings] = None) -> "ExperimentTracker":
        """Tracker for an official research/evaluation run: tracking is mandatory and fails closed."""
        return cls(settings or TrackingSettings.from_env(), required=True)

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    # ---------------------------------------------------------------- connection / experiments
    def client(self) -> Any:
        if self._client is None:
            _mlflow()  # environment defaults (telemetry off) must be set BEFORE any mlflow import

            from mlflow.tracking import MlflowClient  # noqa: PLC0415

            self._client = MlflowClient(tracking_uri=self.settings.tracking_uri)
        return self._client

    def ensure_available(self) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "status": "DISABLED"}
        return self._health(self.settings.tracking_uri, timeout_s=self.settings.timeout_s, retries=self.settings.retries)

    def experiment_id(self, name: Optional[str] = None) -> str:
        name = validate_experiment_name(name or self.settings.experiment_name)
        if name == self.settings.experiment_name and self._experiment_id:
            return self._experiment_id
        c = self.client()
        exp = c.get_experiment_by_name(name)
        if exp is None:
            eid = c.create_experiment(name, tags={"project": "V6", "created_by": ADAPTER_VERSION})
        else:
            if getattr(exp, "lifecycle_stage", "active") != "active":
                raise TrackingConfigError(f"experiment {name!r} is deleted; restore it in the UI instead of recreating it")
            eid = exp.experiment_id
        if name == self.settings.experiment_name:
            self._experiment_id = eid
        return eid

    # ---------------------------------------------------------------- runs
    @contextmanager
    def parent_run(self, run_name: str, tags: Mapping[str, Any], *,
                   required_params: Sequence[str] = (), required_metrics: Sequence[str] = (),
                   required_artifacts: Sequence[str] = (), require_lineage: Optional[bool] = None) -> Iterator[RunHandle]:
        """Parent run for one experiment configuration. On normal exit the run is verified complete, then tagged
        COMPLETE and FINISHED; on any error it is tagged FAILED and the error propagates (wrapped if tracking failed).
        ``require_lineage`` defaults to ``self.required``: an official run is incomplete without logged lineage."""
        validate_parent_tags({k: str(v) for k, v in tags.items()})
        if require_lineage is None:
            require_lineage = self.required
        if require_lineage:
            required_params = tuple(required_params) + (LINEAGE_PARAM,)
            required_artifacts = tuple(required_artifacts) + (LINEAGE_ARTIFACT,)
        if not self.enabled:
            yield RunHandle(self, None, run_name)
            return
        self.ensure_available()
        all_tags = {**{k: str(v) for k, v in tags.items()}, TAG_STATUS: STATUS_RUNNING,
                    "adapter_version": ADAPTER_VERSION, "mlflow.runName": run_name}
        if tags.get("run_purpose") == RUN_PURPOSE_SMOKE:
            all_tags["result_validity"] = "NOT_A_MODEL_RESULT"
        h = self._create(run_name, all_tags)
        yield from self._run_body(h, required_params, required_metrics, required_artifacts)

    @contextmanager
    def child_run(self, parent: RunHandle, fold_id: str, tags: Optional[Mapping[str, Any]] = None, *,
                  required_metrics: Sequence[str] = ()) -> Iterator[RunHandle]:
        """Nested run (e.g. one walk-forward fold) under ``parent``."""
        name = f"{parent.run_name}__fold_{fold_id}"
        if not parent.active:
            yield RunHandle(self, None, name)
            return
        pc = self.client().get_run(parent.run_id).data.tags
        inherit = {k: pc[k] for k in ("project", "phase", "experiment_type", "model_type", "dataset_id",
                                      "validation_type", "run_purpose", "dataset_type", "result_validity") if k in pc}
        all_tags = {**inherit, **{k: str(v) for k, v in (tags or {}).items()}, "fold_id": str(fold_id),
                    "mlflow.parentRunId": parent.run_id, TAG_STATUS: STATUS_RUNNING, "mlflow.runName": name}
        h = self._create(name, all_tags, parent_run_id=parent.run_id)
        parent.children.append(h.run_id)
        yield from self._run_body(h, (), required_metrics, ())

    def _create(self, run_name: str, tags: Dict[str, str], parent_run_id: Optional[str] = None) -> RunHandle:
        try:
            run = self.client().create_run(self.experiment_id(), tags=redact(tags), run_name=run_name)
        except Exception as exc:  # noqa: BLE001
            raise TrackingUnavailableError(f"could not create run {run_name!r}: {exc}") from exc
        return RunHandle(self, run.info.run_id, run_name, parent_run_id=parent_run_id)

    def _run_body(self, h: RunHandle, req_params: Sequence[str], req_metrics: Sequence[str],
                  req_artifacts: Sequence[str]) -> Iterator[RunHandle]:
        try:
            yield h
        except BaseException as exc:
            self._mark_failed(h, exc)
            raise
        try:
            rep = self.verify_run(h.run_id, required_params=req_params, required_metrics=req_metrics,
                                  required_artifacts=req_artifacts, expected_artifact_sha256=h.artifacts,
                                  require_complete_tag=False)
            if not rep["complete"]:
                raise TrackingIncompleteError(f"run {h.run_id} failed completeness verification: {rep['problems']}")
            c = self.client()
            c.set_tag(h.run_id, TAG_STATUS, STATUS_COMPLETE)
            c.set_terminated(h.run_id, status="FINISHED")
        except TrackingIncompleteError as exc:
            self._mark_failed(h, exc)
            raise
        except Exception as exc:  # noqa: BLE001
            self._mark_failed(h, exc)
            raise TrackingIncompleteError(f"run {h.run_id} could not be finalized: {exc}") from exc

    def _mark_failed(self, h: RunHandle, exc: BaseException) -> None:
        try:
            c = self.client()
            c.set_tag(h.run_id, TAG_STATUS, STATUS_FAILED)
            c.set_tag(h.run_id, "failure_reason", redact_value("failure_reason", f"{type(exc).__name__}: {exc}")[:2000])
            c.set_terminated(h.run_id, status="FAILED")
        except Exception:  # noqa: BLE001 - the server may be the thing that failed; the run then stays RUNNING
            pass           # (never COMPLETE), and the original error propagates to the caller.

    # ---------------------------------------------------------------- logging
    def _guard(self, h: RunHandle, what: str, fn: Callable[[], Any]) -> Any:
        if not h.active:
            return None
        try:
            return fn()
        except TrackingError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TrackingIncompleteError(f"{what} failed for run {h.run_id}: {exc}") from exc

    def log_params(self, h: RunHandle, params: Mapping[str, Any]) -> None:
        flat = {k: redact_value(k, v) for k, v in flatten_params(params).items()}
        for k, v in flat.items():
            if len(v) > MAX_PARAM_VALUE_LEN:
                raise TrackingError(f"param {k!r} is {len(v)} chars (> {MAX_PARAM_VALUE_LEN}); log it as an artifact")
        if not h.active:
            return

        def _do() -> None:
            from mlflow.entities import Param  # noqa: PLC0415

            c = self.client()
            existing = c.get_run(h.run_id).data.params
            new = []
            for k, v in sorted(flat.items()):
                if k in existing:
                    if existing[k] != v:
                        raise ParamConflictError(f"param {k!r} already logged as {existing[k]!r}; refusing {v!r}")
                    continue
                new.append(Param(k, v))
            for i in range(0, len(new), 100):
                c.log_batch(h.run_id, params=new[i:i + 100])

        self._guard(h, "log_params", _do)

    def log_metrics(self, h: RunHandle, metrics: Mapping[str, Any], step: int = 0) -> None:
        clean = {k: validate_metric(k, v, step) for k, v in metrics.items()}
        if not h.active:
            return

        def _do() -> None:
            from mlflow.entities import Metric  # noqa: PLC0415

            ts = int(time.time() * 1000)
            ms = [Metric(k, v, ts, step) for k, v in sorted(clean.items())]
            for i in range(0, len(ms), 500):
                self.client().log_batch(h.run_id, metrics=ms[i:i + 500])

        self._guard(h, "log_metrics", _do)

    def set_tags(self, h: RunHandle, tags: Mapping[str, Any]) -> None:
        if TAG_STATUS in tags:
            raise TrackingError(f"{TAG_STATUS} is managed by the adapter")
        clean = {k: str(redact_value(k, str(v)))[:MAX_TAG_VALUE_LEN] for k, v in tags.items()}
        if not h.active:
            return

        def _do() -> None:
            from mlflow.entities import RunTag  # noqa: PLC0415

            self.client().log_batch(h.run_id, tags=[RunTag(k, v) for k, v in sorted(clean.items())])

        self._guard(h, "set_tags", _do)

    def log_dict(self, h: RunHandle, obj: Any, artifact_file: str) -> Optional[str]:
        """Log a JSON artifact (redacted, canonical bytes). Returns the SHA-256 of the uploaded bytes."""
        data = (json.dumps(redact(obj), indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
        if not h.active:
            return None
        rel = Path(artifact_file.replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            raise TrackingError(f"artifact path must be relative: {artifact_file!r}")
        with tempfile.TemporaryDirectory(prefix="v6_mlflow_") as td:
            p = Path(td) / rel.name
            p.write_bytes(data)
            parent = rel.parent.as_posix()
            self._upload(h, p, None if parent in ("", ".") else parent)
        return h.artifacts[rel.as_posix()]

    def log_artifact(self, h: RunHandle, local_path: Path, artifact_dir: Optional[str] = None) -> Optional[str]:
        local_path = Path(local_path)
        if not local_path.is_file():
            raise TrackingError(f"artifact {local_path} is not a file")
        if local_path.suffix.lower() in (".json", ".csv", ".txt", ".md", ".yaml", ".yml", ".log", ".py", ".toml"):
            if contains_secret(local_path.read_text(encoding="utf-8", errors="replace")):
                raise SecretInTrackingDataError(f"{local_path.name} contains secret-looking content; refused")
        if not h.active:
            return None
        self._upload(h, local_path, artifact_dir)
        rel = f"{artifact_dir.strip('/')}/{local_path.name}" if artifact_dir else local_path.name
        return h.artifacts[rel]

    def _upload(self, h: RunHandle, p: Path, artifact_dir: Optional[str]) -> None:
        rel = f"{artifact_dir.strip('/')}/{p.name}" if artifact_dir else p.name
        digest = sha256_file(p)
        if rel in h.artifacts and h.artifacts[rel] != digest:
            raise ParamConflictError(f"artifact {rel!r} already logged with different content")
        self._guard(h, f"log_artifact {rel}", lambda: self.client().log_artifact(h.run_id, str(p), artifact_dir))
        h.artifacts[rel] = digest

    def log_lineage(self, h: RunHandle, lineage: RunLineage) -> None:
        """Lineage params + tags + ``lineage/run_lineage.json`` + an MLflow dataset REFERENCE (no data copied)."""
        lineage.validate()
        self.log_params(h, lineage.as_params())
        d = lineage.dataset
        self.set_tags(h, {"dataset_id": d.dataset_release_id, "dataset_manifest_sha256": d.dataset_manifest_sha256,
                          "git_head": lineage.environment.git_head, "git_dirty": str(lineage.environment.git_dirty)})
        self.log_dict(h, lineage.as_dict(), LINEAGE_ARTIFACT)
        if not h.active:
            return

        if not d.dataset_manifest_path:
            self.set_tags(h, {"dataset_input": "NOT_LOGGED_NO_LOCAL_MANIFEST_PATH"})
            return

        def _do() -> None:
            import warnings  # noqa: PLC0415

            from mlflow.data.dataset_source_registry import resolve_dataset_source  # noqa: PLC0415
            from mlflow.data.meta_dataset import MetaDataset  # noqa: PLC0415
            from mlflow.entities import DatasetInput, InputTag  # noqa: PLC0415

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                src = resolve_dataset_source(Path(d.dataset_manifest_path).resolve().as_uri())
            # MetaDataset = name + digest + source URI only: the dataset itself is never read or uploaded.
            ds = MetaDataset(source=src, name=d.dataset_release_id[:500], digest=d.dataset_manifest_sha256[:32])
            self.client().log_inputs(h.run_id, datasets=[DatasetInput(ds._to_mlflow_entity(),
                                                                      tags=[InputTag("mlflow.data.context", "training_release")])])

        self._guard(h, "log_inputs", _do)

    # ---------------------------------------------------------------- retrieval / verification
    def list_artifacts(self, run_id: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for f in self.client().list_artifacts(run_id, path):
            if f.is_dir:
                out += self.list_artifacts(run_id, f.path)
            else:
                out.append({"path": f.path, "file_size": f.file_size})
        return out

    def download_artifact(self, run_id: str, artifact_path: str, dst_dir: Path) -> Path:
        mlflow = _mlflow()
        return Path(mlflow.artifacts.download_artifacts(run_id=run_id, artifact_path=artifact_path, dst_path=str(dst_dir),
                                                        tracking_uri=self.settings.tracking_uri))

    def verify_run(self, run_id: str, *, required_params: Sequence[str] = (), required_metrics: Sequence[str] = (),
                   required_tags: Sequence[str] = (), required_artifacts: Sequence[str] = (),
                   expected_artifact_sha256: Optional[Mapping[str, str]] = None,
                   require_complete_tag: bool = True) -> Dict[str, Any]:
        """Completeness check: required params/metrics/tags present, artifacts present and byte-identical
        (downloaded and re-hashed), children finished, and (by default) the run FINISHED + tagged COMPLETE."""
        c = self.client()
        run = c.get_run(run_id)
        problems: List[str] = []
        data = run.data
        problems += [f"missing param {p}" for p in required_params if p not in data.params]
        problems += [f"missing metric {m}" for m in required_metrics if m not in data.metrics]
        problems += [f"missing tag {t}" for t in required_tags if t not in data.tags]
        listed = {a["path"] for a in self.list_artifacts(run_id)}
        expected = dict(expected_artifact_sha256 or {})
        problems += [f"missing artifact {a}" for a in list(required_artifacts) + list(expected) if a not in listed]
        if expected:
            with tempfile.TemporaryDirectory(prefix="v6_mlflow_verify_") as td:
                for rel, sha in expected.items():
                    if rel not in listed:
                        continue
                    got = sha256_file(self.download_artifact(run_id, rel, Path(td)))
                    if got != sha:
                        problems.append(f"artifact {rel} sha256 {got} != expected {sha}")
        exp_id = run.info.experiment_id
        children = c.search_runs([exp_id], filter_string=f"tags.mlflow.parentRunId = '{run_id}'", max_results=1000)
        problems += [f"child {r.info.run_id} not complete ({r.info.status}, {r.data.tags.get(TAG_STATUS)})"
                     for r in children if r.info.status != "FINISHED" or r.data.tags.get(TAG_STATUS) != STATUS_COMPLETE]
        if require_complete_tag:
            if run.info.status != "FINISHED":
                problems.append(f"run status {run.info.status}")
            if data.tags.get(TAG_STATUS) != STATUS_COMPLETE:
                problems.append(f"{TAG_STATUS}={data.tags.get(TAG_STATUS)}")
        return {"run_id": run_id, "complete": not problems, "problems": problems, "status": run.info.status,
                "tracking_status": data.tags.get(TAG_STATUS), "children": [r.info.run_id for r in children],
                "artifacts": sorted(listed)}

    def incomplete_runs(self, experiment_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Runs that must not be counted as results (anything not tagged COMPLETE)."""
        eid = self.experiment_id(experiment_name)
        runs = self.client().search_runs([eid], max_results=5000)
        return [{"run_id": r.info.run_id, "run_name": r.info.run_name, "status": r.info.status,
                 "tracking_status": r.data.tags.get(TAG_STATUS)} for r in runs
                if r.data.tags.get(TAG_STATUS) != STATUS_COMPLETE]


# =============================================================================================== autolog (prepared, OFF)
AUTOLOG_FRAMEWORKS = {"sklearn": "scikit-learn", "lightgbm": "lightgbm"}


def autolog_compatibility(framework: str) -> Dict[str, Any]:
    """Report only. Autologging stays disabled until an isolated compatibility test has passed for the pinned
    versions (nested fold runs + custom trading metrics), see docs/MLFLOW_SETUP.md."""
    from .lineage import _version

    if framework not in AUTOLOG_FRAMEWORKS:
        raise TrackingConfigError(f"unsupported autolog framework {framework!r}")
    return {"framework": framework, "installed_version": _version(AUTOLOG_FRAMEWORKS[framework]),
            "mlflow_version": _version("mlflow"), "enabled": False,
            "status": "NOT_ENABLED_REQUIRES_ISOLATED_COMPATIBILITY_TEST"}


def enable_autolog(framework: str, *, compatibility_test_passed: bool) -> None:
    """Explicit opt-in for a future training run. Never logs or registers models automatically."""
    rep = autolog_compatibility(framework)
    if not compatibility_test_passed:
        raise TrackingConfigError(f"{framework} autolog requires a passed isolated compatibility test first")
    if rep["installed_version"] is None:
        raise TrackingConfigError(f"{framework} is not installed")
    mlflow = _mlflow()
    mod = getattr(mlflow, framework)
    mod.autolog(log_models=False, log_datasets=False, silent=True, exclusive=False)


# =============================================================================================== server
def storage_layout(root: Path) -> Dict[str, Path]:
    root = Path(root).resolve()
    return {"root": root, "db": root / "mlflow.db", "artifacts": root / "artifacts", "logs": root / "logs",
            "reports": root / "reports"}


def backend_store_uri(root: Path) -> str:
    """Absolute SQLite URI, e.g. sqlite:///E:/trading-bot/.../mlflow.db (never relative to the CWD)."""
    db = storage_layout(root)["db"]
    if not db.is_absolute():
        raise TrackingConfigError("SQLite path must be absolute")
    return "sqlite:///" + db.as_posix()


def server_args(root: Path, port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> List[str]:
    if host not in ("127.0.0.1", "::1"):
        raise TrackingConfigError("the tracking server binds to loopback only")
    lay = storage_layout(root)
    return ["server", "--backend-store-uri", backend_store_uri(root), "--serve-artifacts",
            "--artifacts-destination", lay["artifacts"].as_uri(), "--host", host, "--port", str(port), "--workers", "1"]


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((host, port)) == 0


OFFLINE_GUARD_ENV = "CI_OFFLINE_NETGUARD"


def non_loopback_probe_skipped() -> bool:
    """True when the offline network guard is active: CI (``CI_OFFLINE_NETGUARD=1``) or a default pytest run, where
    ``ml_data/tests/conftest.py`` installs ``ml_data.testing.netguard``. The non-loopback probe below has to connect
    to this machine's own non-loopback addresses, which the guard counts as network access by design (R3-04), so
    under the guard the bind address is verified from the kernel's socket table instead (``listening_addresses``).
    A normal (unguarded) run on the owner's machine still runs the probe."""
    if os.environ.get(OFFLINE_GUARD_ENV, "").strip() == "1":
        return True
    guard = sys.modules.get("ml_data.testing.netguard")
    return bool(guard is not None and getattr(guard, "installed", lambda: False)())


def non_loopback_reachable(port: int) -> List[str]:
    """Local non-loopback IPv4 addresses on which ``port`` accepts connections (must be empty).

    Returns [] without probing when ``non_loopback_probe_skipped()``; callers record that status."""
    if non_loopback_probe_skipped():
        return []
    addrs = set()
    try:
        addrs.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: no packet is sent for a UDP connect
            addrs.add(s.getsockname()[0])
    except OSError:
        pass
    out = []
    for a in sorted(x for x in addrs if not x.startswith("127.")):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            if s.connect_ex((a, port)) == 0:
                out.append(a)
    return out


def _proc_net_listeners(port: int) -> List[str]:
    """Linux: local addresses in LISTEN state on ``port`` read from /proc/net/tcp{,6} (no network access)."""
    import ipaddress

    out = set()
    for name, width in (("/proc/net/tcp", 8), ("/proc/net/tcp6", 32)):
        try:
            with open(name, encoding="ascii") as fh:
                lines = fh.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            if len(f) < 4 or f[3] != "0A":                       # 0A = TCP_LISTEN
                continue
            addr_hex, port_hex = f[1].split(":")
            if int(port_hex, 16) != int(port) or len(addr_hex) != width:
                continue
            # the kernel prints each 32-bit word in host (little-endian) byte order
            raw = b"".join(bytes.fromhex(addr_hex[i:i + 8])[::-1] for i in range(0, width, 8))
            ip = ipaddress.ip_address(raw)
            mapped = getattr(ip, "ipv4_mapped", None)
            out.add(str(mapped if mapped is not None else ip))
    return sorted(out)


def listening_addresses(port: int) -> List[str]:
    """Local addresses in LISTEN state on ``port``: Windows via Get-NetTCPConnection, Linux via /proc/net/tcp{,6};
    [] where neither is available."""
    if os.name != "nt":
        return _proc_net_listeners(port) if sys.platform.startswith("linux") else []
    cmd = (f"Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue | "
           "Select-Object -ExpandProperty LocalAddress")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=60)
    return sorted({x.strip() for x in r.stdout.splitlines() if x.strip()})


def _venv_mlflow() -> str:
    exe = Path(sys.executable).with_name("mlflow.exe" if os.name == "nt" else "mlflow")
    if not exe.is_file():
        raise TrackingConfigError(f"mlflow CLI not found next to {sys.executable}; install ml_data/requirements.txt")
    return str(exe)


def _server_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.update({"MLFLOW_DISABLE_TELEMETRY": "true", "DO_NOT_TRACK": "true", "MLFLOW_DISABLE_AGENT_HINT": "1"})
    return env


def start_server_process(root: Path, port: int, log_file: Path) -> subprocess.Popen:
    """Start a server in the background (used by the smoke test). Refuses an occupied port; never kills anything."""
    if port_in_use(port):
        raise TrackingConfigError(f"port {port} is already in use on 127.0.0.1; not starting a second server")
    lay = storage_layout(root)
    for k in ("artifacts", "logs", "reports"):
        lay[k].mkdir(parents=True, exist_ok=True)
    fh = open(log_file, "ab")
    return subprocess.Popen([_venv_mlflow(), *server_args(root, port)], cwd=str(lay["root"]), stdout=fh,
                            stderr=subprocess.STDOUT, env=_server_env(), **_own_group())


def _own_group() -> Dict[str, Any]:
    """Popen kwargs giving the server its own process group (Windows) / session (POSIX), so stopping it reaches the
    whole server tree (``mlflow server`` -> uvicorn workers) and nothing else."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """POSIX: signal the server's own process group (its pgid == its pid, from start_new_session)."""
    try:
        if os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, sig)
            return
    except (ProcessLookupError, PermissionError):
        return
    os.kill(proc.pid, sig)


def _descendant_pids(pid: int) -> List[int]:
    """PIDs of every process started (directly or indirectly) by ``pid`` (Windows CIM; POSIX: none)."""
    if os.name != "nt":
        return []
    cmd = ("$all = Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId; "
           f"$todo = @({int(pid)}); $out = @(); while ($todo.Count) {{ $p = $todo[0]; $todo = @($todo | Select-Object -Skip 1); "
           "$kids = @($all | Where-Object { $_.ParentProcessId -eq $p } | ForEach-Object { $_.ProcessId }); "
           "$out += $kids; $todo += $kids }; $out -join ','")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=60)
    return [int(x) for x in r.stdout.strip().split(",") if x.strip().isdigit()]


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=30)
    return str(pid) in r.stdout


def stop_server_process(proc: subprocess.Popen, timeout_s: float = 30.0, port: Optional[int] = None) -> str:
    """Stop a server WE started: CTRL_BREAK to its own process group (graceful), then wait until every descendant
    has exited and the port is free. Only the PIDs of this server's own process tree are ever force-stopped."""
    kids = _descendant_pids(proc.pid)
    mode = "graceful"
    if proc.poll() is None:
        try:
            if os.name == "nt":
                import signal

                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                import signal

                _signal_group(proc, signal.SIGTERM)
            proc.wait(timeout=timeout_s)
        except Exception:  # noqa: BLE001
            mode = "forced"
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            else:
                import signal

                _signal_group(proc, signal.SIGKILL)
            proc.wait(timeout=timeout_s)
    if os.name != "nt":  # the group may outlive its leader (uvicorn workers): wait for the port, then force the group
        deadline = time.time() + timeout_s
        while time.time() < deadline and port is not None and port_in_use(port):
            time.sleep(0.5)
        if port is not None and port_in_use(port):
            import signal

            mode = "forced"
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            time.sleep(1.0)
    deadline = time.time() + timeout_s
    while time.time() < deadline and (any(_pid_alive(k) for k in kids) or (port is not None and port_in_use(port))):
        time.sleep(0.5)
    left = [k for k in kids if _pid_alive(k)]
    if left:
        mode = "forced"
        for k in left:
            subprocess.run(["taskkill", "/PID", str(k), "/T", "/F"], capture_output=True) if os.name == "nt" else os.kill(k, 9)
    if port is not None and port_in_use(port):
        raise TrackingError(f"port {port} still in use after stopping the server tree {proc.pid}")
    return mode


def wait_ready(uri: str, timeout_s: float = 90.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            check_server(uri, timeout_s=2.0, retries=0)
            return
        except TrackingUnavailableError:
            time.sleep(1.0)
    raise TrackingUnavailableError(f"server at {uri} did not become ready within {timeout_s}s")


def serve(root: Path, port: int) -> int:
    """Foreground server for the user's terminal (Ctrl+C stops it). Output is also appended to logs/."""
    lay = storage_layout(root)
    for k in ("artifacts", "logs", "reports"):
        lay[k].mkdir(parents=True, exist_ok=True)
    uri = f"http://127.0.0.1:{port}"
    if port_in_use(port):
        try:
            check_server(uri, timeout_s=2.0, retries=0)
            print(f"[mlflow] an MLflow server is already answering on {uri}; not starting another one.")
            return 0
        except TrackingUnavailableError:
            print(f"[mlflow] PORT CONFLICT: 127.0.0.1:{port} is used by another program. Nothing was stopped. "
                  f"Free the port or set MLFLOW_PORT / -Port to another value.", file=sys.stderr)
            return 2
    log = lay["logs"] / f"mlflow_server_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.log"
    args = [_venv_mlflow(), *server_args(root, port)]
    print(f"[mlflow] backend  : {backend_store_uri(root)}")
    print(f"[mlflow] artifacts: {lay['artifacts']}")
    print(f"[mlflow] log      : {log}")
    print(f"[mlflow] UI       : {uri}   (Ctrl+C to stop)")
    with open(log, "ab") as fh:
        # Own process group: Ctrl+C reaches only this launcher, which then stops the server tree gracefully.
        proc = subprocess.Popen(args, cwd=str(lay["root"]), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=_server_env(), **_own_group())
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                fh.write(line)
                fh.flush()
                sys.stdout.write(line.decode("utf-8", errors="replace"))
                sys.stdout.flush()
        except KeyboardInterrupt:
            print("\n[mlflow] stopping ...")
        finally:
            stop_server_process(proc, port=port)
    return proc.returncode or 0


# =============================================================================================== smoke test
def _smoke_fixture(dir_: Path) -> Tuple[Path, Dict[str, Any]]:
    """Deterministic synthetic fixture (12 rows). Not market data; tagged synthetic_smoke_only everywhere."""
    rows = [{"i": i, "x": round(math.sin(i) * 0.5 + 0.5, 6), "y": i % 2} for i in range(12)]
    fx = {"dataset_type": SMOKE_DATASET_TYPE, "fixture_version": "smoke-fixture-v1", "rows": rows}
    p = dir_ / "synthetic_smoke_fixture_manifest.json"
    p.write_text(json.dumps(fx, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    return p, fx


def run_smoke(tracker: ExperimentTracker, work_dir: Path) -> Dict[str, Any]:
    """Steps 2-14 of the smoke contract against a running server. Returns ids and verification results."""
    from .lineage import DatasetIdentity, ExecutionIdentity, capture_code_environment, config_sha256

    work_dir.mkdir(parents=True, exist_ok=True)
    fx_path, fx = _smoke_fixture(work_dir)
    env = capture_code_environment(random_seed=20261203)
    lineage = RunLineage(
        dataset=DatasetIdentity(dataset_release_id="synthetic_smoke_fixture_v1", dataset_manifest_sha256=sha256_file(fx_path),
                                symbol_universe=("SMOKE_A", "SMOKE_B"), eligible_instrument_count=2,
                                start_date="2020-01-02", end_date="2020-01-03", timeframes=("5m",), total_row_count=len(fx["rows"]),
                                feature_schema_version="smoke-none", label_contract_version="smoke-none",
                                corporate_action_mode="RAW", calendar_eligibility_version="smoke-none",
                                dataset_manifest_path=fx_path.resolve().as_posix()),
        execution=ExecutionIdentity(scanner_strategy_version="smoke-none", candidate_generation_version="smoke-none",
                                    simulator_version="smoke-none", execution_cost_config_sha256=config_sha256({"smoke": True}),
                                    entry_exit_policy="smoke-none", prediction_horizon="smoke-none"),
        environment=env)
    tags = {"project": "V6", "phase": "Phase3_Baseline", "experiment_type": "MetaLabeling", "model_type": "NoModel_Smoke",
            "dataset_id": "synthetic_smoke_fixture_v1", "validation_type": "WalkForward", "run_purpose": RUN_PURPOSE_SMOKE,
            "dataset_type": SMOKE_DATASET_TYPE}
    params = {"smoke.fixture_version": fx["fixture_version"], "smoke.rows": len(fx["rows"]), "split.train_end": "2020-01-02",
              "threshold.policy": "none_smoke", "seed": 20261203}
    metrics = {"smoke_check_value": 1.0, "smoke_row_count": float(len(fx["rows"]))}
    payload = {"purpose": "integration smoke test only - not a model result", "fixture_sha256": sha256_file(fx_path),
               "rows": len(fx["rows"]), "created_utc": datetime.now(UTC).isoformat()}
    name = build_run_name("NoModel-Smoke", "synthetic-smoke-v1", "parent")
    child_id = None
    with tracker.parent_run(name, tags, required_params=list(params), required_metrics=list(metrics),
                            required_artifacts=["smoke/smoke_payload.json", "lineage/run_lineage.json"]) as run:
        run.log_params(params)
        run.log_metrics(metrics)
        run.log_lineage(lineage)
        payload_sha = run.log_dict(payload, "smoke/smoke_payload.json")
        with tracker.child_run(run, "f0", required_metrics=["fold_smoke_check"]) as child:
            child.log_metric("fold_smoke_check", 1.0, step=0)
            child_id = child.run_id
        parent_id = run.run_id
    c = tracker.client()
    exp = c.get_experiment_by_name(tracker.settings.experiment_name)
    got = c.get_run(parent_id)
    checks = {
        "experiment_found": exp is not None and exp.experiment_id == got.info.experiment_id,
        "params_match": all(got.data.params.get(k) == v for k, v in flatten_params(params).items()),
        "metrics_match": all(got.data.metrics.get(k) == v for k, v in metrics.items()),
        "tags_ok": got.data.tags.get("run_purpose") == RUN_PURPOSE_SMOKE
        and got.data.tags.get("dataset_type") == SMOKE_DATASET_TYPE
        and got.data.tags.get("result_validity") == "NOT_A_MODEL_RESULT",
        "child_linked": c.get_run(child_id).data.tags.get("mlflow.parentRunId") == parent_id,
        "child_metric": c.get_run(child_id).data.metrics.get("fold_smoke_check") == 1.0,
        "dataset_input_reference_only": [d.dataset.digest for d in (got.inputs.dataset_inputs or [])]
        == [lineage.dataset.dataset_manifest_sha256[:32]],
    }
    with tempfile.TemporaryDirectory(prefix="v6_mlflow_dl_") as td:
        dl = tracker.download_artifact(parent_id, "smoke/smoke_payload.json", Path(td))
        checks["artifact_download_sha256_match"] = sha256_file(dl) == payload_sha
    ver = tracker.verify_run(parent_id, required_params=list(flatten_params(params)), required_metrics=list(metrics),
                             required_tags=list(REQUIRED_PARENT_TAGS),
                             expected_artifact_sha256={"smoke/smoke_payload.json": payload_sha})
    checks["verify_run_complete"] = ver["complete"]
    return {"experiment_id": got.info.experiment_id, "parent_run_id": parent_id, "child_run_id": child_id,
            "payload_sha256": payload_sha, "artifacts": tracker.list_artifacts(parent_id), "checks": checks,
            "verification": ver, "params": params, "metrics": metrics}


def run_managed_smoke(root: Path, port: int, report_path: Optional[Path] = None) -> Dict[str, Any]:
    """Full 16-step smoke: start server, smoke run, verify, stop, restart, verify persistence, stop."""
    uri = f"http://127.0.0.1:{port}"
    settings = TrackingSettings(tracking_uri=uri, experiment_name=DEFAULT_EXPERIMENT, enabled=True, storage_root=root)
    lay = storage_layout(root)
    lay["logs"].mkdir(parents=True, exist_ok=True)
    log = lay["logs"] / f"smoke_server_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.log"
    rep: Dict[str, Any] = {"adapter_version": ADAPTER_VERSION, "tracking_uri": uri, "backend_store_uri": backend_store_uri(root),
                           "artifacts_destination": lay["artifacts"].as_uri(), "server_log": str(log)}
    proc = start_server_process(root, port, log)
    try:
        wait_ready(uri)
        rep["health_first_start"] = check_server(uri)
        rep["listening_addresses"] = listening_addresses(port)
        rep["non_loopback_reachable"] = non_loopback_reachable(port)
        rep["non_loopback_probe"] = "SKIPPED_OFFLINE_GUARD" if non_loopback_probe_skipped() else "RAN"
        tracker = ExperimentTracker(settings, required=True)
        # The synthetic fixture is kept next to the store so the run's dataset reference stays resolvable.
        fx_dir = lay["reports"] / "smoke_fixtures" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        rep["smoke"] = run_smoke(tracker, fx_dir)
        ui = __import__("requests").get(uri + "/", timeout=10)
        rep["ui_root_http_status"] = ui.status_code
        rep["ui_root_is_html"] = "<html" in ui.text.lower()
    finally:
        rep["first_stop"] = stop_server_process(proc, port=port)
    proc2 = start_server_process(root, port, log)
    try:
        wait_ready(uri)
        t2 = ExperimentTracker(settings, required=True)
        s = rep["smoke"]
        ver = t2.verify_run(s["parent_run_id"], required_params=list(flatten_params(s["params"])),
                            required_metrics=list(s["metrics"]), required_tags=list(REQUIRED_PARENT_TAGS),
                            expected_artifact_sha256={"smoke/smoke_payload.json": s["payload_sha256"]})
        r2 = t2.client().get_run(s["parent_run_id"])
        rep["after_restart"] = {"verification": ver, "same_run_found": r2.info.run_id == s["parent_run_id"],
                                "child_found": t2.client().get_run(s["child_run_id"]).info.run_id == s["child_run_id"],
                                "metrics_match": all(r2.data.metrics.get(k) == v for k, v in s["metrics"].items())}
    finally:
        rep["second_stop"] = stop_server_process(proc2, port=port)
    files = [p for p in lay["artifacts"].rglob("*") if p.is_file()]
    rep["artifact_store"] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files),
                             "parquet_files": sum(1 for p in files if p.suffix == ".parquet")}
    rep["stray_cwd_stores"] = [str(p) for p in (Path.cwd() / "mlruns", Path.cwd() / "mlflow.db", Path.cwd() / "mlartifacts")
                               if p.exists()]
    c = rep["smoke"]["checks"]
    a = rep["after_restart"]
    rep["passed"] = bool(all(c.values()) and a["verification"]["complete"] and a["same_run_found"] and a["child_found"]
                         and a["metrics_match"] and not rep["non_loopback_reachable"]
                         and all(x in ("127.0.0.1", "::1") for x in rep["listening_addresses"])
                         and rep["ui_root_http_status"] == 200 and rep["artifact_store"]["parquet_files"] == 0
                         and not rep["stray_cwd_stores"])
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    return rep


# =============================================================================================== CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="V6 MLflow local tracking utilities")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="configuration + server health + localhost binding check")
    sv = sub.add_parser("serve", help="run the local tracking server in the foreground (Ctrl+C stops it)")
    sv.add_argument("--port", type=int, default=int(os.environ.get("MLFLOW_PORT") or DEFAULT_PORT))
    sv.add_argument("--storage-root", default=os.environ.get("MLFLOW_STORAGE_ROOT") or str(DEFAULT_STORAGE_ROOT))
    sm = sub.add_parser("smoke", help="managed smoke test: starts, verifies, restarts and stops its own server")
    sm.add_argument("--port", type=int, default=DEFAULT_PORT)
    sm.add_argument("--storage-root", default=str(DEFAULT_STORAGE_ROOT))
    sm.add_argument("--report", default=None)
    vr = sub.add_parser("verify-run", help="completeness check of one run on the running server")
    vr.add_argument("--run-id", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        return serve(Path(a.storage_root), a.port)
    if a.cmd == "smoke":
        root = Path(a.storage_root)
        report = Path(a.report) if a.report else storage_layout(root)["reports"] / (
            f"smoke_report_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json")
        rep = run_managed_smoke(root, a.port, report)
        print(json.dumps({"passed": rep["passed"], "parent_run_id": rep["smoke"]["parent_run_id"],
                          "child_run_id": rep["smoke"]["child_run_id"], "report": str(report)}, indent=2))
        return 0 if rep["passed"] else 1
    s = TrackingSettings.from_env()
    if a.cmd == "doctor":
        out: Dict[str, Any] = {"tracking_uri": s.tracking_uri, "experiment": s.experiment_name, "enabled": s.enabled,
                               "storage_root": str(storage_layout(s.storage_root)["root"]),
                               "backend_store_uri": backend_store_uri(s.storage_root)}
        try:
            out["health"] = check_server(s.tracking_uri, timeout_s=s.timeout_s, retries=0)
            out["listening_addresses"] = listening_addresses(s.port)
            out["non_loopback_reachable"] = non_loopback_reachable(s.port)
            out["non_loopback_probe"] = "SKIPPED_OFFLINE_GUARD" if non_loopback_probe_skipped() else "RAN"
        except TrackingUnavailableError as exc:
            out["health"] = {"ok": False, "error": str(exc)}
        out["autolog"] = {f: autolog_compatibility(f) for f in AUTOLOG_FRAMEWORKS}
        print(json.dumps(out, indent=2, default=str))
        return 0 if out["health"].get("ok") else 1
    t = ExperimentTracker(s, required=False)  # read-only diagnostic: verifies an existing run, starts none
    print(json.dumps(t.verify_run(a.run_id), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
