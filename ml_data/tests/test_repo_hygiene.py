"""Repository hygiene guards: Python line endings and the optional-MLflow boundary.

* ``*.py text eol=lf`` is set in .gitattributes. 22 Python files were committed with CRLF (21 CRLF + 1 mixed) and are
  deliberately NOT renormalized here (that needs a dedicated, reviewed commit); this guard stops the set from growing.
* MLflow is an optional extra (ml_data/requirements-mlflow.txt): nothing outside ``ml_data/experiments`` may import it,
  and importing the core packages must not load it.
"""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ML = REPO_ROOT / "ml_data"

# Committed with CRLF (or mixed) line endings before the eol=lf rule; never add to this list.
LEGACY_CRLF_PY = frozenset({
    "ml_data/instruments/registry.py", "ml_data/instruments/repository.py",
    "ml_data/pipeline/b2_2_reclassify.py", "ml_data/pipeline/b2_4_audit.py",
    "ml_data/pipeline/cohort_corporate_actions.py", "ml_data/pipeline/cohort_v2.py",
    "ml_data/pipeline/corporate_actions_ingestion.py", "ml_data/pipeline/dcg_v2.py", "ml_data/pipeline/final55_gaps.py",
    "ml_data/pipeline/full_session_evidence.py", "ml_data/pipeline/gap_recovery.py",
    "ml_data/pipeline/identity_adjudication.py", "ml_data/pipeline/identity_closure.py", "ml_data/pipeline/pilot_sip.py",
    "ml_data/pipeline/replay_all.py", "ml_data/pipeline/sec_archive_verify.py",
    "ml_data/pipeline/security_identity_evidence.py", "ml_data/pipeline/trade_evidence.py",
    "ml_data/tests/pipeline/test_phase1_cohort_v2.py", "ml_data/tests/pipeline/test_phase1_post_batch_closure.py",
    "ml_data/tests/predictions/test_prediction_final_remediation.py", "ml_data/universes/security_master.py",
})
# Normalized to LF in the working tree; the committed blob (3b2a282) is still CRLF until the next commit of this file.
NORMALIZED_PENDING_COMMIT = frozenset({"ml_data/pipeline/corporate_actions.py"})

needs_git = pytest.mark.skipif(shutil.which("git") is None or not (REPO_ROOT / ".git").exists(),
                               reason="needs a git checkout")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT), check=True, capture_output=True, text=True).stdout


def test_gitattributes_forces_lf_for_python() -> None:
    lines = [ln.split() for ln in (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()]
    assert ["*.py", "text", "eol=lf"] in lines


@needs_git
def test_git_resolves_eol_lf_for_python_files() -> None:
    out = _git("check-attr", "text", "eol", "--", "ml_data/pipeline/corporate_actions.py", "ml_data/models/pipeline_e2e.py")
    assert out.count(": eol: lf") == 2 and out.count(": text: set") == 2, out


def test_corporate_actions_has_no_carriage_returns() -> None:
    assert b"\r" not in (ML / "pipeline" / "corporate_actions.py").read_bytes()


@needs_git
def test_no_new_crlf_python_files() -> None:
    index_crlf, work_crlf = set(), set()
    for ln in _git("ls-files", "--eol", "--", "*.py").splitlines():
        i, w, *_ = ln.split()
        path = ln.split("\t", 1)[1]
        if i in ("i/crlf", "i/mixed"):
            index_crlf.add(path)
        if w in ("w/crlf", "w/mixed"):
            work_crlf.add(path)
    assert index_crlf <= LEGACY_CRLF_PY | NORMALIZED_PENDING_COMMIT, sorted(index_crlf - LEGACY_CRLF_PY)
    assert work_crlf <= LEGACY_CRLF_PY, sorted(work_crlf - LEGACY_CRLF_PY)


def _imports_mlflow(path: Path) -> bool:
    tree = ast.parse(path.read_bytes(), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "mlflow" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "mlflow":
            return True
    return False


def test_only_the_experiments_package_imports_mlflow() -> None:
    allowed = (ML / "experiments", ML / "tests" / "experiments")
    offenders = [p.relative_to(REPO_ROOT).as_posix() for p in ML.rglob("*.py")
                 if not any(a in p.parents for a in allowed) and _imports_mlflow(p)]
    assert offenders == []


def test_core_requirements_do_not_pull_mlflow() -> None:
    core = (ML / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "mlflow" not in core
    extra = [ln.strip() for ln in (ML / "requirements-mlflow.txt").read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    assert extra == ["mlflow==3.18.0"]


def test_importing_core_packages_does_not_load_mlflow() -> None:
    code = ("import sys, json\n"
            "import ml_data, ml_data.models, ml_data.research, ml_data.predictions, ml_data.labels, ml_data.features\n"
            "import ml_data.pipeline.corporate_actions, ml_data.models.pipeline_e2e\n"
            "import ml_data.experiments.lineage, ml_data.experiments.mlflow_tracking, ml_data.experiments.walk_forward_tracking\n"
            "print(json.dumps(sorted(m for m in sys.modules if m == 'mlflow' or m.startswith('mlflow.'))))\n")
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT), check=True, capture_output=True,
                         text=True).stdout
    assert json.loads(out.strip().splitlines()[-1]) == []
