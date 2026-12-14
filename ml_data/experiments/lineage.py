"""Dataset, execution and code/environment lineage contract for every V6 model run.

A run records REFERENCES and HASHES (release id, manifest SHA-256, counts, versions), never a copy of the historical
dataset. ``RunLineage.as_params()`` gives the flat MLflow parameter view; ``RunLineage.as_dict()`` the JSON artifact.
No MLflow import here: the contract is usable (and testable) without the tracking server.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as md
import json
import platform
import re
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

LINEAGE_CONTRACT_VERSION = "v6-run-lineage-v1"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK_FILES = ("ml_data/requirements.txt", "ml_data/requirements-mlflow.lock.txt", "requirements.txt")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UNTRACKED_HASH_LIMIT = 20 * 1024 * 1024


class LineageError(ValueError):
    """Raised when a lineage record is incomplete or inconsistent."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise LineageError(msg)


def _nonempty(v: Any, name: str) -> None:
    _req(isinstance(v, str) and v.strip() != "", f"{name} must be a non-empty string")


@dataclass(frozen=True)
class DatasetIdentity:
    dataset_release_id: str
    dataset_manifest_sha256: str
    symbol_universe: Tuple[str, ...]
    eligible_instrument_count: int
    start_date: str
    end_date: str
    timeframes: Tuple[str, ...]
    total_row_count: int
    feature_schema_version: str
    label_contract_version: str
    corporate_action_mode: str
    calendar_eligibility_version: str
    dataset_manifest_path: Optional[str] = None

    def validate(self) -> None:
        for n in ("dataset_release_id", "feature_schema_version", "label_contract_version", "corporate_action_mode",
                  "calendar_eligibility_version"):
            _nonempty(getattr(self, n), n)
        _req(bool(_SHA256.match(self.dataset_manifest_sha256 or "")), "dataset_manifest_sha256 must be 64 lowercase hex")
        _req(len(self.symbol_universe) > 0 and all(isinstance(s, str) and s for s in self.symbol_universe),
             "symbol_universe must be a non-empty tuple of symbols")
        _req(len(set(self.symbol_universe)) == len(self.symbol_universe), "symbol_universe has duplicates")
        _req(isinstance(self.eligible_instrument_count, int) and 0 < self.eligible_instrument_count <= len(self.symbol_universe),
             "eligible_instrument_count must be in 1..len(symbol_universe)")
        _req(isinstance(self.total_row_count, int) and self.total_row_count > 0, "total_row_count must be a positive int")
        _req(len(self.timeframes) > 0, "timeframes must be non-empty")
        try:
            s, e = date.fromisoformat(self.start_date), date.fromisoformat(self.end_date)
        except (TypeError, ValueError) as exc:
            raise LineageError(f"start_date/end_date must be ISO dates: {exc}") from None
        _req(s <= e, "start_date must not be after end_date")


@dataclass(frozen=True)
class ExecutionIdentity:
    scanner_strategy_version: str
    candidate_generation_version: str
    simulator_version: str
    execution_cost_config_sha256: str
    entry_exit_policy: str
    prediction_horizon: str

    def validate(self) -> None:
        for n in ("scanner_strategy_version", "candidate_generation_version", "simulator_version", "entry_exit_policy",
                  "prediction_horizon"):
            _nonempty(getattr(self, n), n)
        _req(bool(_SHA256.match(self.execution_cost_config_sha256 or "")), "execution_cost_config_sha256 must be 64 lowercase hex")


@dataclass(frozen=True)
class CodeEnvironment:
    git_head: str
    git_dirty: bool
    code_fingerprint: str
    python_version: str
    mlflow_version: str
    sklearn_version: Optional[str]
    lightgbm_version: Optional[str]
    dependency_lock_sha256: str
    random_seed: int

    def validate(self) -> None:
        _req(bool(re.match(r"^[0-9a-f]{40}$", self.git_head or "")), "git_head must be a full 40-hex commit id")
        _req(isinstance(self.git_dirty, bool), "git_dirty must be bool")
        for n in ("code_fingerprint", "dependency_lock_sha256"):
            _req(bool(_SHA256.match(getattr(self, n) or "")), f"{n} must be 64 lowercase hex")
        _nonempty(self.python_version, "python_version")
        _nonempty(self.mlflow_version, "mlflow_version")
        _req(isinstance(self.random_seed, int) and not isinstance(self.random_seed, bool) and self.random_seed >= 0,
             "random_seed must be a non-negative int")


@dataclass(frozen=True)
class RunLineage:
    dataset: DatasetIdentity
    execution: ExecutionIdentity
    environment: CodeEnvironment
    contract_version: str = field(default=LINEAGE_CONTRACT_VERSION)

    def validate(self) -> "RunLineage":
        self.dataset.validate()
        self.execution.validate()
        self.environment.validate()
        return self

    def as_dict(self) -> Dict[str, Any]:
        return {"contract_version": self.contract_version, "dataset": asdict(self.dataset),
                "execution": asdict(self.execution), "environment": asdict(self.environment)}

    def as_params(self) -> Dict[str, str]:
        """Flat MLflow parameters. The full symbol list goes to the JSON artifact; params carry its count and hash."""
        out: Dict[str, str] = {"lineage.contract_version": self.contract_version}
        for prefix, obj in (("data", self.dataset), ("exec", self.execution), ("env", self.environment)):
            for k, v in asdict(obj).items():
                if k == "symbol_universe":
                    out[f"{prefix}.symbol_universe_count"] = str(len(v))
                    out[f"{prefix}.symbol_universe_sha256"] = hashlib.sha256(",".join(sorted(v)).encode()).hexdigest()
                    continue
                if k == "dataset_manifest_path":
                    continue
                out[f"{prefix}.{k}"] = ",".join(v) if isinstance(v, (list, tuple)) else ("" if v is None else str(v))
        return out


# --------------------------------------------------------------------------------------------- capture helpers
def _git(args: Sequence[str], cwd: Path) -> bytes:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, check=True, timeout=120).stdout


def dependency_lock_fingerprint(repo_root: Path = REPO_ROOT, lock_files: Iterable[str] = DEFAULT_LOCK_FILES) -> str:
    """SHA-256 over the installed distribution set (name==version, sorted) plus the content of the lock/pin files."""
    h = hashlib.sha256()
    dists = sorted({f"{(d.metadata['Name'] or '').lower()}=={d.version}" for d in md.distributions() if d.metadata["Name"]})
    h.update("\n".join(dists).encode())
    for f in lock_files:
        p = repo_root / f
        h.update(f"\n#file:{f}\n".encode())
        h.update(p.read_bytes().replace(b"\r\n", b"\n") if p.is_file() else b"<absent>")
    return h.hexdigest()


def code_fingerprint(repo_root: Path = REPO_ROOT) -> Tuple[str, str, bool]:
    """(HEAD, fingerprint, dirty). Fingerprint = SHA-256 of HEAD + `git diff HEAD --binary` + untracked (non-ignored)
    file names and contents, so two runs share it only when their working trees are byte-identical."""
    head = _git(["rev-parse", "HEAD"], repo_root).decode().strip()
    diff = _git(["diff", "HEAD", "--binary"], repo_root)
    untracked = sorted(x for x in _git(["ls-files", "--others", "--exclude-standard", "-z"], repo_root).decode().split("\0") if x)
    h = hashlib.sha256()
    h.update(head.encode())
    h.update(diff)
    for rel in untracked:
        p = repo_root / rel
        h.update(f"\n#untracked:{rel}\n".encode())
        try:
            size = p.stat().st_size
            h.update(sha256_file(p).encode() if size <= _UNTRACKED_HASH_LIMIT else f"<size:{size}>".encode())
        except OSError:
            h.update(b"<unreadable>")
    dirty = bool(diff) or bool(untracked)
    return head, h.hexdigest(), dirty


def _version(dist: str) -> Optional[str]:
    try:
        return md.version(dist)
    except md.PackageNotFoundError:
        return None


def capture_code_environment(random_seed: int, repo_root: Path = REPO_ROOT,
                             lock_files: Iterable[str] = DEFAULT_LOCK_FILES) -> CodeEnvironment:
    head, fp, dirty = code_fingerprint(repo_root)
    return CodeEnvironment(git_head=head, git_dirty=dirty, code_fingerprint=fp, python_version=platform.python_version(),
                           mlflow_version=_version("mlflow") or "", sklearn_version=_version("scikit-learn"),
                           lightgbm_version=_version("lightgbm"),
                           dependency_lock_sha256=dependency_lock_fingerprint(repo_root, lock_files), random_seed=random_seed)


def config_sha256(config: Mapping[str, Any]) -> str:
    """Canonical SHA-256 of a JSON-serializable configuration (e.g. the execution-cost configuration)."""
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def dataset_identity_from_release(release_dir: Path, *, start_date: str, end_date: str, timeframes: Sequence[str],
                                  feature_schema_version: str, label_contract_version: str, corporate_action_mode: str,
                                  calendar_eligibility_version: str) -> DatasetIdentity:
    """Identity of a Phase 1 release built by ``ml_data.pipeline.phase1_release`` (release_manifest.json + counts.json).
    Verifies the release's own file hashes before trusting it."""
    man_p = release_dir / "release_manifest.json"
    man = json.loads(man_p.read_text(encoding="utf-8"))
    for name, sha in man["files_sha256"].items():
        if sha256_file(release_dir / name) != sha:
            raise LineageError(f"release file {name} does not match its manifest hash")
    counts = json.loads((release_dir / "counts.json").read_text(encoding="utf-8"))
    universe = tuple(man["training_universe"])
    rows = counts.get("rows_eligible") or {}
    tf_key = {"5m": "canonical_5m", "15m": "research_15m", "1h": "research_1h"}
    total = sum(int(rows.get(tf_key.get(t, t), 0)) for t in timeframes)
    return DatasetIdentity(dataset_release_id=man["release_id"], dataset_manifest_sha256=sha256_file(man_p),
                           symbol_universe=universe, eligible_instrument_count=len(universe), start_date=start_date,
                           end_date=end_date, timeframes=tuple(timeframes), total_row_count=total,
                           feature_schema_version=feature_schema_version, label_contract_version=label_contract_version,
                           corporate_action_mode=corporate_action_mode,
                           calendar_eligibility_version=calendar_eligibility_version,
                           dataset_manifest_path=man_p.resolve().as_posix())


def verify_lineage(lineage: RunLineage, *, require_manifest_file: bool, repo_root: Path = REPO_ROOT) -> RunLineage:
    """Full verification before an official run starts (fail closed):
    1. the contract validates;
    2. the dataset manifest file exists and its SHA-256 equals ``dataset_manifest_sha256`` (required when
       ``require_manifest_file``; checked whenever a path is given);
    3. the environment record describes THIS checkout (git HEAD and working-tree fingerprint recomputed now) and the
       dependency-lock fingerprint of THIS interpreter."""
    lineage.validate()
    d = lineage.dataset
    if d.dataset_manifest_path is None:
        if require_manifest_file:
            raise LineageError("official runs need dataset_manifest_path to verify the dataset manifest hash")
    else:
        p = Path(d.dataset_manifest_path)
        if not p.is_file():
            raise LineageError(f"dataset manifest {p} does not exist")
        got = sha256_file(p)
        if got != d.dataset_manifest_sha256:
            raise LineageError(f"dataset manifest {p.name} sha256 {got} != lineage {d.dataset_manifest_sha256}")
    head, fp, dirty = code_fingerprint(repo_root)
    env = lineage.environment
    if (env.git_head, env.code_fingerprint, env.git_dirty) != (head, fp, dirty):
        raise LineageError("lineage environment does not describe the current checkout (git HEAD / working tree "
                           "changed since capture_code_environment)")
    if env.dependency_lock_sha256 != dependency_lock_fingerprint(repo_root):
        raise LineageError("lineage dependency_lock_sha256 does not match the running interpreter's installed set")
    return lineage
