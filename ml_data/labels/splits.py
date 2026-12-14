"""Chronological purged and embargoed train/test split validation utilities."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Sequence, Tuple

from .models import LabelRecord

_UTC = timezone.utc


class LeakageError(RuntimeError):
    """Raised when train/test split validation detects label overlap, embargo violation, or future leakage."""


@dataclass(frozen=True)
class PurgedEmbargoSplit:
    train: List[LabelRecord]
    test: List[LabelRecord]
    purged_count: int
    embargoed_count: int


def _to_utc(dt: datetime, field_name: str) -> datetime:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise LeakageError(f"{field_name} must be timezone-aware (got {dt!r})")
    return dt.astimezone(_UTC)


def _validate_record_interval(r: LabelRecord) -> Tuple[datetime, datetime]:
    """Verify single-record causal ordering and return UTC (decision_ts_utc, label_available_ts_utc)."""
    dec = _to_utc(r.decision_ts_utc, "decision_ts_utc")
    fc = _to_utc(r.feature_cutoff_utc, "feature_cutoff_utc")
    if fc > dec:
        raise LeakageError(f"Feature cutoff {fc.isoformat()} exceeds decision_ts {dec.isoformat()}")
    if r.earliest_executable_utc is not None:
        ee = _to_utc(r.earliest_executable_utc, "earliest_executable_utc")
        if ee < dec or ee < fc:
            raise LeakageError(
                f"Earliest executable {ee.isoformat()} precedes decision_ts/feature_cutoff ({dec.isoformat()})"
            )
    if r.label_start_ts_utc is not None:
        ls = _to_utc(r.label_start_ts_utc, "label_start_ts_utc")
        if ls < dec:
            raise LeakageError(f"label_start_ts_utc {ls.isoformat()} precedes decision_ts {dec.isoformat()}")
    if r.label_end_ts_utc is not None:
        le = _to_utc(r.label_end_ts_utc, "label_end_ts_utc")
        if le < dec:
            raise LeakageError(f"label_end_ts_utc {le.isoformat()} precedes decision_ts {dec.isoformat()}")
        if r.label_start_ts_utc is not None and le < _to_utc(r.label_start_ts_utc, "label_start_ts_utc"):
            raise LeakageError(f"label_end_ts_utc {le.isoformat()} precedes label_start_ts_utc")
    else:
        le = dec
    if r.label_available_ts_utc is not None:
        avail = _to_utc(r.label_available_ts_utc, "label_available_ts_utc")
        if avail < le or avail < dec:
            raise LeakageError(
                f"label_available_ts_utc {avail.isoformat()} precedes label_end/decision_ts ({le.isoformat()})"
            )
    else:
        avail = dec
    return dec, avail


def purged_embargo_split(
    records: Sequence[LabelRecord],
    *,
    test_start_utc: datetime,
    test_end_utc: datetime,
    embargo_delta: timedelta = timedelta(0),
) -> PurgedEmbargoSplit:
    """Create a purged & embargoed chronological split around [test_start_utc, test_end_utc]."""
    ts_start = _to_utc(test_start_utc, "test_start_utc")
    ts_end = _to_utc(test_end_utc, "test_end_utc")
    if ts_end < ts_start:
        raise LeakageError(f"Malformed split bounds: test_end_utc {ts_end.isoformat()} < test_start_utc {ts_start.isoformat()}")
    if embargo_delta < timedelta(0):
        raise LeakageError(f"embargo_delta must be >= 0 (got {embargo_delta!r})")

    checked = []
    for r in records:
        dec, avail = _validate_record_interval(r)
        checked.append((r, dec, avail))
    checked.sort(key=lambda item: (item[1], item[0].instrument_id, item[0].horizon_bars))

    test_items = [item for item in checked if ts_start <= item[1] <= ts_end]
    test: List[LabelRecord] = [item[0] for item in test_items]
    test_avail_max = max(item[2] for item in test_items) if test_items else ts_end
    embargo_end = max(ts_end, test_avail_max) + embargo_delta

    train: List[LabelRecord] = []
    purged = 0
    embargoed = 0

    for r, dec, avail in checked:
        if ts_start <= dec <= ts_end:
            continue
        # Purge any prior record whose resolution interval [dec, avail] overlaps test start ts_start
        if dec < ts_start and avail >= ts_start:
            purged += 1
            continue
        # Embargo any post-test record in (ts_end, max(ts_end, test_avail_max) + embargo_delta]
        if ts_end < dec <= embargo_end:
            embargoed += 1
            continue
        train.append(r)

    return PurgedEmbargoSplit(train=train, test=test, purged_count=purged, embargoed_count=embargoed)


def validate_no_leakage(
    train: Sequence[LabelRecord],
    test: Sequence[LabelRecord],
    *,
    embargo_delta: timedelta = timedelta(0),
    test_end_utc: Optional[datetime] = None,
) -> None:
    """Assert zero label overlap, zero embargo violations, UTC interval validity, and feature_cutoff <= decision_ts.

    Formal protected interval contract:
      - Pre-test train records (decision < test_min): must satisfy label_available < test_min (purged).
      - Protected test & embargo interval: [test_min, max(test_end, test_max) + embargo_delta] inclusive on both
        endpoints, covering test decisions [test_min, test_end], unresolved test resolution horizons
        (test_end, test_max], and post-resolution embargo (test_max, test_horizon_end + embargo_delta].
    """
    if embargo_delta < timedelta(0):
        raise LeakageError(f"embargo_delta must be >= 0 (got {embargo_delta!r})")

    checked_train = [(r, *_validate_record_interval(r)) for r in train]
    checked_test = [(r, *_validate_record_interval(r)) for r in test]

    if not checked_train or not checked_test:
        return

    test_min = min(dec for _, dec, _ in checked_test)
    observed_test_end = max(dec for _, dec, _ in checked_test)
    if test_end_utc is not None:
        norm_end = _to_utc(test_end_utc, "test_end_utc")
        if norm_end < observed_test_end:
            raise LeakageError(
                f"Malformed test_end_utc {norm_end.isoformat()} precedes max test decision {observed_test_end.isoformat()}"
            )
        test_end = norm_end
    else:
        test_end = observed_test_end

    test_max = max(avail for _, _, avail in checked_test)
    protected_end = max(test_end, test_max) + embargo_delta

    for r, tr_dec, tr_avail in checked_train:
        if tr_dec < test_min and tr_avail >= test_min:
            raise LeakageError(
                f"Train label {r.instrument_id}@{tr_dec.isoformat()} overlaps test window (available {tr_avail.isoformat()})"
            )
        if test_min <= tr_dec <= protected_end:
            raise LeakageError(
                f"Train label {r.instrument_id}@{tr_dec.isoformat()} violates protected test/embargo interval "
                f"[{test_min.isoformat()}, {protected_end.isoformat()}]"
            )
