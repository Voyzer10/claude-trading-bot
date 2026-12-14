"""Assembly of the prospective research tables (run once, when the pre-registered analysis gate opens).

Feature snapshots (no outcome column) and the outcome ledger are separate tables joined only by
``prospective_candidate_id``. Neither is a model-training dataset or a production label release.
"""
from __future__ import annotations

import io
import math
from collections import Counter
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from . import spec as S

FORBIDDEN_IN_SNAPSHOT = ("net_r", "gross_r", "cost_r", "label", "outcome_state", "exit_reason", "exit_price")


def tables(records: Iterable[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    from ..phase3 import data as P3D

    snaps, ledger = [], []
    acc: Dict[str, Any] = {"partitions": 0, "sessions": set(), "by_disposition": Counter(), "by_symbol": {},
                           "by_session_status": Counter(), "feature_missing": Counter(), "candidates": 0}
    for rec in records:
        if rec.get("synthetic"):
            raise RuntimeError("synthetic partition in genuine assembly")
        acc["partitions"] += 1
        acc["sessions"].add(rec["trading_date"])
        acc["by_session_status"][rec["session_status"]] += 1
        for c in rec["candidates"]:
            acc["candidates"] += 1
            acc["by_disposition"][c["disposition"]] += 1
            acc["by_symbol"].setdefault(c["symbol"], Counter())[c["disposition"]] += 1
            for f, r in c["feature_missing_reasons"].items():
                acc["feature_missing"][f"{f}:{r}"] += 1
            snaps.append({"prospective_candidate_id": c["prospective_candidate_id"],
                          "scanner_candidate_id": c["scanner_candidate_id"], "symbol": c["symbol"],
                          "exchange": c["exchange"], "side": c["side"], "trading_date": c["trading_date"],
                          "decision_timestamp_utc": c["decision_timestamp_utc"],
                          "window_input_snapshot_sha256": c["window"]["input_snapshot_sha256"],
                          "window_rows": c["window"]["rows"], "disposition": c["disposition"],
                          "feature_schema_version": S.SNAPSHOT_SCHEMA_VERSION,
                          **{f: c["features"][f] for f in S.PRIMARY_NAMES},
                          S.COMPARATOR["name"]: c["comparator"][S.COMPARATOR["name"]],
                          **{f"v1__{k}": v for k, v in c["v1_features"].items()},
                          **{f"ref__{k}": v for k, v in c["reference_features"].items()}})
            o = c["outcome"]
            resolved = c["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE"
            ledger.append({"prospective_candidate_id": c["prospective_candidate_id"], "symbol": c["symbol"],
                           "trading_date": c["trading_date"], "disposition": c["disposition"],
                           "outcome_state": o.get("outcome_state"), "outcome_reason": o.get("outcome_reason"),
                           "gross_r": o.get("gross_r"), "total_cost_r": o.get("cost_r"), "net_r": o.get("net_r"),
                           "label": P3D.binary_label(o["net_r"]) if resolved else None,
                           "label_role": "statistical association only (not a training label release)"})
    for s in snaps:
        bad = [k for k in s if k.lower() in FORBIDDEN_IN_SNAPSHOT]
        if bad:
            raise RuntimeError(f"outcome columns in the snapshot table: {bad}")
    ids = [s["prospective_candidate_id"] for s in snaps]
    if len(ids) != len(set(ids)):
        raise RuntimeError("duplicate prospective candidate ids")
    accounting = {"partitions": acc["partitions"], "sessions": len(acc["sessions"]), "candidates": acc["candidates"],
                  "by_disposition": dict(acc["by_disposition"]), "by_session_status": dict(acc["by_session_status"]),
                  "by_symbol": {k: dict(v) for k, v in sorted(acc["by_symbol"].items())},
                  "feature_missingness": dict(acc["feature_missing"]),
                  "identity_holds": sum(acc["by_disposition"].values()) == acc["candidates"],
                  "disposition_codes": list(S.DISPOSITION_CODES)}
    return snaps, ledger, accounting


def label_summary(ledger: List[Mapping[str, Any]]) -> Dict[str, Any]:
    prim = [r for r in ledger if r["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE"]
    take = sum(1 for r in prim if r["label"] == 1)
    return {"primary_rows": len(prim), "take": take, "skip": len(prim) - take,
            "by_outcome_state": dict(Counter(r["outcome_state"] for r in prim)),
            "excluded_by_disposition": dict(Counter(r["disposition"] for r in ledger
                                                    if r["disposition"] != "PRIMARY_ELIGIBLE_CANDIDATE"))}


def to_parquet(rows: List[Mapping[str, Any]]) -> bytes:
    import pandas as pd

    buf = io.BytesIO()
    pd.DataFrame(rows).to_parquet(buf, index=False, engine="pyarrow", compression="zstd")
    return buf.getvalue()


def quality_report(snaps: List[Mapping[str, Any]]) -> Dict[str, Any]:
    out = {}
    cols = list(S.PRIMARY_NAMES) + [S.COMPARATOR["name"]]
    for f in cols:
        vals = [s[f] for s in snaps]
        ok = [v for v in vals if v is not None and not (isinstance(v, float) and math.isnan(v))]
        out[f] = {"rows": len(vals), "available": len(ok), "availability": len(ok) / len(vals) if vals else None}
    return {"features": out, "label_free": True}
