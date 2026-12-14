"""Point-in-time feature engineering for Phase 2+ ML research."""
from __future__ import annotations

from .builder import (
    FeatureSnapshot,
    build_point_in_time_features,
    read_feature_snapshots_parquet,
    write_feature_snapshots_parquet,
)
from .indicators import FEATURE_NAMES, FEATURE_SCHEMA_VERSION, compute_point_in_time_feature_matrix

__all__ = [
    "FEATURE_NAMES",
    "FEATURE_SCHEMA_VERSION",
    "FeatureSnapshot",
    "build_point_in_time_features",
    "compute_point_in_time_feature_matrix",
    "read_feature_snapshots_parquet",
    "write_feature_snapshots_parquet",
]
