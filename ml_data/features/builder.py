"""Point-in-time FeatureSnapshot builder & Parquet persistence with content hashing."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from ..instruments.identity import normalize_decimal_str
from ..storage.canonical_schema import CanonicalCandle
from ..storage.parquet import win_long_path
from .indicators import FEATURE_NAMES, FEATURE_SCHEMA_VERSION, compute_point_in_time_feature_matrix


@dataclass(frozen=True)
class FeatureSnapshot:
    feature_snapshot_id: str
    instrument_id: str
    as_of_utc: datetime
    source_candle_end_utc: datetime
    feature_schema_version: str
    feature_names: Tuple[str, ...]
    values: Tuple[Decimal, ...]
    content_sha256: str

    def as_dict(self) -> Dict[str, Decimal]:
        return dict(zip(self.feature_names, self.values))


def build_point_in_time_features(
    candles_5m: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    as_of_utc: Optional[datetime] = None,
) -> Tuple[FeatureSnapshot, ...]:
    """Build deterministic, leakage-free FeatureSnapshots for all 5m bars <= as_of_utc."""
    if not candles_5m:
        return ()
    if as_of_utc is not None:
        if as_of_utc.tzinfo is None or as_of_utc.utcoffset() is None:
            raise ValueError("as_of_utc must be timezone-aware UTC")
        scoped_5m = [c for c in candles_5m if c.timestamp_end_utc <= as_of_utc]
        scoped_15m = [c for c in candles_15m if c.timestamp_end_utc <= as_of_utc]
        scoped_1h = [c for c in candles_1h if c.timestamp_end_utc <= as_of_utc]
    else:
        scoped_5m = list(candles_5m)
        scoped_15m = list(candles_15m)
        scoped_1h = list(candles_1h)

    if not scoped_5m:
        return ()
    ordered_5m = sorted(scoped_5m, key=lambda c: c.timestamp_start_utc)
    mat = compute_point_in_time_feature_matrix(ordered_5m, candles_15m=scoped_15m, candles_1h=scoped_1h)

    snapshots: List[FeatureSnapshot] = []
    for c, row in zip(ordered_5m, mat):
        vals = tuple(row[name] for name in FEATURE_NAMES)
        payload = {
            "instrument_id": c.instrument_id,
            "as_of_utc": c.timestamp_end_utc.astimezone(timezone.utc).isoformat(),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "features": {name: normalize_decimal_str(val) for name, val in zip(FEATURE_NAMES, vals)},
        }
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        snapshots.append(
            FeatureSnapshot(
                feature_snapshot_id=f"fs_{sha[:16]}",
                instrument_id=c.instrument_id,
                as_of_utc=c.timestamp_end_utc.astimezone(timezone.utc),
                source_candle_end_utc=c.timestamp_end_utc.astimezone(timezone.utc),
                feature_schema_version=FEATURE_SCHEMA_VERSION,
                feature_names=FEATURE_NAMES,
                values=vals,
                content_sha256=sha,
            )
        )
    return tuple(snapshots)


def write_feature_snapshots_parquet(snapshots: Sequence[FeatureSnapshot], path: str) -> str:
    wpath = win_long_path(path)
    os.makedirs(os.path.dirname(wpath), exist_ok=True)
    rows = [
        {
            "feature_snapshot_id": s.feature_snapshot_id,
            "instrument_id": s.instrument_id,
            "as_of_utc": s.as_of_utc.isoformat(),
            "source_candle_end_utc": s.source_candle_end_utc.isoformat(),
            "feature_schema_version": s.feature_schema_version,
            "feature_names": list(s.feature_names),
            "values": [normalize_decimal_str(v) for v in s.values],
            "content_sha256": s.content_sha256,
        }
        for s in snapshots
    ]
    schema = pa.schema([
        ("feature_snapshot_id", pa.string()),
        ("instrument_id", pa.string()),
        ("as_of_utc", pa.string()),
        ("source_candle_end_utc", pa.string()),
        ("feature_schema_version", pa.string()),
        ("feature_names", pa.list_(pa.string())),
        ("values", pa.list_(pa.string())),
        ("content_sha256", pa.string()),
    ])
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), wpath, compression="zstd")
    return path


def read_feature_snapshots_parquet(path: str) -> Tuple[FeatureSnapshot, ...]:
    rows = pq.read_table(win_long_path(path)).to_pylist()
    out: List[FeatureSnapshot] = []
    for r in rows:
        out.append(
            FeatureSnapshot(
                feature_snapshot_id=r["feature_snapshot_id"],
                instrument_id=r["instrument_id"],
                as_of_utc=datetime.fromisoformat(r["as_of_utc"]).astimezone(timezone.utc),
                source_candle_end_utc=datetime.fromisoformat(r["source_candle_end_utc"]).astimezone(timezone.utc),
                feature_schema_version=r["feature_schema_version"],
                feature_names=tuple(r["feature_names"]),
                values=tuple(Decimal(v) for v in r["values"]),
                content_sha256=r["content_sha256"],
            )
        )
    return tuple(out)
