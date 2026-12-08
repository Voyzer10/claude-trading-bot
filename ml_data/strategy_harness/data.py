"""Canonical bar input for the harness: validated per-symbol series and a causal (no-lookahead) view.

Bars come from ``storage.canonical_schema.CanonicalCandle`` or ``providers.ProviderBar`` records (any provider);
the harness never fetches data itself. Every bar must lie inside a verified regular session of its exchange, be
strictly ordered, have the declared timeframe/adjustment, and start before the sealed 2026+ partition.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..us.config import NY_TZ
from .spec import DEVELOPMENT_CUTOFF_UTC

UTC = timezone.utc
TIMEFRAME_STEP = {"1m": timedelta(minutes=1), "5m": timedelta(minutes=5), "15m": timedelta(minutes=15), "1h": timedelta(hours=1)}


class HarnessDataError(ValueError):
    """Input bars violate the harness data contract."""


class HoldoutDataError(HarnessDataError):
    """Input bars reach into the sealed 2026+ partition."""


class LookaheadError(RuntimeError):
    """A strategy tried to read a bar after the current decision bar."""


@dataclass(frozen=True)
class HarnessBar:
    symbol: str
    exchange: str
    timeframe: str
    adjustment: str
    start_utc: datetime
    end_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source_record_id: str

    def __post_init__(self) -> None:
        for n in ("open", "high", "low", "close", "volume"):
            v = getattr(self, n)
            if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite():
                raise HarnessDataError(f"{n} must be a finite Decimal")
        for n in ("start_utc", "end_utc"):
            t = getattr(self, n)
            if not isinstance(t, datetime) or t.tzinfo is None or t.utcoffset() != timedelta(0):
                raise HarnessDataError(f"{n} must be a UTC-aware datetime")
        if self.timeframe not in TIMEFRAME_STEP or self.end_utc - self.start_utc != TIMEFRAME_STEP[self.timeframe]:
            raise HarnessDataError("bar duration does not match its timeframe")
        if not (self.low > 0 and self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close)):
            raise HarnessDataError(f"invalid OHLC for {self.symbol} at {self.start_utc.isoformat()}")
        if self.volume < 0:
            raise HarnessDataError("negative volume")

    @property
    def session_date(self) -> date:
        return self.start_utc.astimezone(NY_TZ).date()

    def fingerprint_row(self) -> List[str]:
        return [self.symbol, self.start_utc.isoformat(), str(self.open), str(self.high), str(self.low), str(self.close),
                str(self.volume), self.source_record_id]

    @classmethod
    def from_canonical(cls, c: Any) -> "HarnessBar":
        """From ml_data.storage.canonical_schema.CanonicalCandle (its own validation has already run)."""
        exch = str(c.calendar_id).upper()
        if exch not in ("XNYS", "XNAS"):
            raise HarnessDataError(f"canonical candle calendar {c.calendar_id!r} is not a supported US equity calendar")
        return cls(symbol=str(c.instrument_id).split(":")[-1], exchange=exch, timeframe=c.timeframe,
                   adjustment=c.adjustment_mode, start_utc=c.timestamp_start_utc, end_utc=c.timestamp_end_utc,
                   open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume, source_record_id=c.source_record_id)

    @classmethod
    def from_provider_bar(cls, b: Any, *, exchange: str) -> "HarnessBar":
        """From ml_data.providers.ProviderBar (any provider adapter)."""
        return cls(symbol=b.symbol, exchange=exchange, timeframe=b.timeframe, adjustment=b.adjustment,
                   start_utc=b.start_utc, end_utc=b.end_utc, open=b.open, high=b.high, low=b.low, close=b.close,
                   volume=b.volume, source_record_id=b.source_record_id)


@dataclass(frozen=True)
class DatasetProvenance:
    """Where a series came from. Every field is mandatory; a run refuses series whose provenance is incomplete,
    whose quality status is not accepted by the frozen spec, or that are synthetic when the spec forbids it."""
    dataset_id: str
    dataset_version: str
    provider_id: str
    source_snapshot_ids: Tuple[str, ...]
    retrieval_run_ids: Tuple[str, ...]
    quality_status: str
    storage_rights: str                  # as declared by the provider descriptor at retrieval time
    is_synthetic: bool

    def __post_init__(self) -> None:
        for n in ("dataset_id", "dataset_version", "provider_id", "quality_status", "storage_rights"):
            v = getattr(self, n)
            if not isinstance(v, str) or not v.strip():
                raise HarnessDataError(f"provenance.{n} is required")
        for n in ("source_snapshot_ids", "retrieval_run_ids"):
            v = getattr(self, n)
            if not isinstance(v, tuple) or not v or any(not isinstance(x, str) or not x.strip() for x in v):
                raise HarnessDataError(f"provenance.{n} must be a non-empty tuple of ids")
        if not isinstance(self.is_synthetic, bool):
            raise HarnessDataError("provenance.is_synthetic must be a bool")

    def to_dict(self) -> Dict[str, Any]:
        return {"dataset_id": self.dataset_id, "dataset_version": self.dataset_version, "provider_id": self.provider_id,
                "source_snapshot_ids": list(self.source_snapshot_ids), "retrieval_run_ids": list(self.retrieval_run_ids),
                "quality_status": self.quality_status, "storage_rights": self.storage_rights, "is_synthetic": self.is_synthetic}


class BarSeries:
    """Validated, strictly ordered regular-session bars for one symbol, with provenance and completeness stats."""

    def __init__(self, symbol: str, exchange: str, timeframe: str, adjustment: str, bars: Iterable[HarnessBar], *,
                 data_end_exclusive_utc: datetime, provenance: DatasetProvenance) -> None:
        from ..calendars.us_equity import USEquityCalendarAdapter

        if not isinstance(provenance, DatasetProvenance):
            raise HarnessDataError(f"{symbol}: DatasetProvenance is required")
        if data_end_exclusive_utc > DEVELOPMENT_CUTOFF_UTC:
            raise HoldoutDataError("data window may not extend into the sealed 2026+ partition")
        rows = list(bars)
        cal = USEquityCalendarAdapter(calendar_id=exchange).inner
        self._sessions: Dict[date, Tuple[datetime, datetime]] = {}
        prev = None
        for b in rows:
            if (b.symbol, b.exchange, b.timeframe, b.adjustment) != (symbol, exchange, timeframe, adjustment):
                raise HarnessDataError(f"bar identity mismatch in series {symbol}: {b.symbol}/{b.exchange}/{b.timeframe}/{b.adjustment}")
            if b.start_utc >= DEVELOPMENT_CUTOFF_UTC or b.end_utc > DEVELOPMENT_CUTOFF_UTC:
                raise HoldoutDataError(f"{symbol} bar at {b.start_utc.isoformat()} is in the sealed 2026+ partition")
            if b.end_utc > data_end_exclusive_utc:
                raise HarnessDataError(f"{symbol} bar at {b.start_utc.isoformat()} is after the frozen evaluation window")
            if prev is not None and b.start_utc < prev.end_utc:
                raise HarnessDataError(f"{symbol} bars are not strictly ordered / overlap at {b.start_utc.isoformat()}")
            d = b.session_date
            if d not in self._sessions:
                sb = cal.session_bounds(d, require_verified=True)
                if sb is None:
                    raise HarnessDataError(f"{symbol} bar on {d} is not in a verified {exchange} session")
                self._sessions[d] = (sb[0].astimezone(UTC), sb[1].astimezone(UTC))
            o, c = self._sessions[d]
            if not (o <= b.start_utc and b.end_utc <= c):
                raise HarnessDataError(f"{symbol} bar at {b.start_utc.isoformat()} is outside the regular session")
            prev = b
        self.symbol, self.exchange, self.timeframe, self.adjustment = symbol, exchange, timeframe, adjustment
        self.step = TIMEFRAME_STEP[timeframe]
        self.bars: Tuple[HarnessBar, ...] = tuple(rows)
        self.provenance = provenance
        # completeness vs the verified calendar over every session between the first and last bar (inclusive)
        expected = 0
        if rows:
            d = rows[0].session_date
            while d <= rows[-1].session_date:
                sb = cal.session_bounds(d, require_verified=True)
                if sb is not None:
                    expected += int((sb[1] - sb[0]) / self.step)
                    if d not in self._sessions:
                        self._sessions[d] = (sb[0].astimezone(UTC), sb[1].astimezone(UTC))
                d += timedelta(days=1)
        self.expected_bars = expected
        self.missing_bars = expected - len(rows)
        self.zero_volume_bars = sum(1 for b in rows if b.volume == 0)

    def missing_fraction(self) -> Decimal:
        return Decimal(0) if self.expected_bars == 0 else Decimal(self.missing_bars) / Decimal(self.expected_bars)

    def session_bounds(self, d: date) -> Tuple[datetime, datetime]:
        return self._sessions[d]

    def __len__(self) -> int:
        return len(self.bars)

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        h.update(json.dumps([self.symbol, self.exchange, self.timeframe, self.adjustment]).encode())
        h.update(json.dumps(self.provenance.to_dict(), sort_keys=True).encode())
        for b in self.bars:
            h.update(json.dumps(b.fingerprint_row()).encode())
        return h.hexdigest()


def dataset_fingerprint(series: Sequence[BarSeries]) -> str:
    return hashlib.sha256(json.dumps(sorted((s.symbol, s.fingerprint()) for s in series)).encode()).hexdigest()


SNAPSHOT_CHUNK = 64


def _init_snapshot(s: "BarSnapshot", chunks: Tuple[Tuple[HarnessBar, ...], ...], tail: Tuple[HarnessBar, ...]) -> None:
    """Module-level initialiser (R1-10): refuses a second initialisation, so no method of a finished snapshot can
    rebind its contents."""
    try:
        object.__getattribute__(s, "_n")
    except AttributeError:
        pass
    else:
        raise AttributeError("BarSnapshot is immutable")
    object.__setattr__(s, "_chunks", chunks)
    object.__setattr__(s, "_tail", tail)
    object.__setattr__(s, "_n", len(chunks) * SNAPSHOT_CHUNK + len(tail))


def session_bounds_lookup(series: "BarSeries", session_date: Optional[date] = None) -> Callable[[date], Tuple[datetime, datetime]]:
    """A session-bounds function for causal views (R1-06): a plain function over a read-only copy of calendar session
    bounds (known in advance; not market data). Unlike the bound method ``series.session_bounds`` it holds no
    reference to the ``BarSeries`` or its bars. With ``session_date`` (what views use, R2-03) the table holds only that
    session, so a view cannot learn which later sessions the series covers; other dates raise KeyError."""
    src = series._sessions
    table = MappingProxyType(dict(src) if session_date is None else {session_date: src[session_date]})

    def session_bounds(d: date) -> Tuple[datetime, datetime]:
        return table[d]
    return session_bounds


class BarSnapshot:
    """Immutable snapshot of a bar-history prefix (M-02).

    Full chunks of ``SNAPSHOT_CHUNK`` bars are immutable tuples shared by every later snapshot; only the partial tail
    (< SNAPSHOT_CHUNK bars) is private to the snapshot. Creating a snapshot after each append therefore costs
    O(SNAPSHOT_CHUNK) amortised (plus O(n / SNAPSHOT_CHUNK) once per completed chunk), indexing is O(1), and a
    retained snapshot never changes or grows. Any attribute assignment raises.
    """

    __slots__ = ("_chunks", "_tail", "_n")

    def __init__(self, chunks: Tuple[Tuple[HarnessBar, ...], ...], tail: Tuple[HarnessBar, ...]) -> None:
        chunks, tail = tuple(tuple(c) for c in chunks), tuple(tail)
        if any(len(c) != SNAPSHOT_CHUNK for c in chunks) or len(tail) >= SNAPSHOT_CHUNK:
            raise ValueError("malformed bar snapshot")
        _init_snapshot(self, chunks, tail)

    @classmethod
    def _trusted(cls, chunks: Tuple[Tuple[HarnessBar, ...], ...], tail: Tuple[HarnessBar, ...]) -> "BarSnapshot":
        """O(1) construction from VisibleHistory, whose tuples are already immutable and well-formed."""
        s = object.__new__(cls)
        _init_snapshot(s, chunks, tail)
        return s

    @classmethod
    def of(cls, bars: Sequence[HarnessBar]) -> "BarSnapshot":
        bars = tuple(bars)
        k = len(bars) // SNAPSHOT_CHUNK * SNAPSHOT_CHUNK
        return cls(tuple(bars[i:i + SNAPSHOT_CHUNK] for i in range(0, k, SNAPSHOT_CHUNK)), bars[k:])

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("BarSnapshot is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("BarSnapshot is immutable")

    def __len__(self) -> int:
        return self._n

    def __getitem__(self, j: int) -> HarnessBar:
        if not isinstance(j, int) or isinstance(j, bool):
            raise TypeError("integer index required")
        if j < 0:
            j += self._n
        if not 0 <= j < self._n:
            raise IndexError("snapshot index out of range")
        full = len(self._chunks) * SNAPSHOT_CHUNK
        return self._chunks[j // SNAPSHOT_CHUNK][j % SNAPSHOT_CHUNK] if j < full else self._tail[j - full]

    def range(self, a: int, b: int) -> Tuple[HarnessBar, ...]:
        a, b = max(0, a), min(self._n, b)
        return tuple(self[j] for j in range(a, b))


class VisibleHistory:
    """Run-internal, append-only per-symbol history from which immutable snapshots are taken."""

    __slots__ = ("_chunks", "_tail", "_snap")

    def __init__(self) -> None:
        self._chunks: Tuple[Tuple[HarnessBar, ...], ...] = ()
        self._tail: Tuple[HarnessBar, ...] = ()
        self._snap: Any = None

    def append(self, bar: HarnessBar) -> None:
        self._tail = self._tail + (bar,)
        if len(self._tail) == SNAPSHOT_CHUNK:
            self._chunks = self._chunks + (self._tail,)
            self._tail = ()
        self._snap = None

    def __len__(self) -> int:
        return len(self._chunks) * SNAPSHOT_CHUNK + len(self._tail)

    def snapshot(self) -> BarSnapshot:
        if self._snap is None:
            self._snap = BarSnapshot._trusted(self._chunks, self._tail)
        return self._snap


class CausalBarView:
    """Read-only view of one symbol's bars up to and including the decision bar; access beyond it raises.

    The view holds an immutable ``BarSnapshot`` (M-02) of the bars visible when it was created, the decision index
    and a plain session-bounds function over a read-only copy of the calendar bounds of the decision session only
    (``session_bounds_lookup``; R1-06, R2-03); no ``BarSeries`` reference, direct or via a bound method. Inside
    ``run_frozen_hypothesis`` the snapshot contains only bars that started at or before the global decision timestamp,
    so no attribute of the view (private ones included) and no view retained across calls can reach a later bar (F-01),
    and a retained view never changes. Out of scope: in-process introspection that bypasses Python's object model
    (stack frames via ``sys._getframe``, ``gc`` referrer walks, ``object.__setattr__``); a strategy is trusted not to
    use it (R2-03). Attribute assignment raises. ``CausalBarView(series, index)`` remains available for direct
    use; it snapshots ``series.bars[:index + 1]``.
    """

    __slots__ = ("__bars", "__index", "__symbol", "__sessions")

    def __init__(self, series: BarSeries, index: int) -> None:
        if not 0 <= index < len(series):
            raise IndexError("decision index out of range")
        self.__init(BarSnapshot.of(series.bars[: index + 1]), index, series.symbol,
                    session_bounds_lookup(series, series.bars[index].session_date))

    def __init(self, snap: BarSnapshot, index: int, symbol: str, sessions: Callable[[date], Tuple[datetime, datetime]]) -> None:
        object.__setattr__(self, "_CausalBarView__bars", snap)
        object.__setattr__(self, "_CausalBarView__index", index)
        object.__setattr__(self, "_CausalBarView__symbol", symbol)
        object.__setattr__(self, "_CausalBarView__sessions", sessions)

    @classmethod
    def _over_visible(cls, symbol: str, visible: BarSnapshot, index: int,
                      sessions: Callable[[date], Tuple[datetime, datetime]]) -> "CausalBarView":
        """Harness-internal constructor over an immutable snapshot of the bars visible at the decision time."""
        if not isinstance(visible, BarSnapshot):
            raise TypeError("an immutable BarSnapshot is required")
        if getattr(sessions, "__self__", None) is not None:   # R1-06: a bound method would expose its owner (series)
            raise TypeError("sessions must be a plain function (use session_bounds_lookup), not a bound method")
        if not 0 <= index < len(visible):
            raise IndexError("decision index out of range")
        v = object.__new__(cls)
        v.__init(visible, index, symbol, sessions)
        return v

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("CausalBarView is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("CausalBarView is read-only")

    @property
    def symbol(self) -> str:
        return self.__symbol

    @property
    def index(self) -> int:
        return self.__index

    @property
    def current(self) -> HarnessBar:
        return self.__bars[self.__index]

    def __len__(self) -> int:
        return self.__index + 1

    def __getitem__(self, i: int) -> HarnessBar:
        if not isinstance(i, int) or isinstance(i, bool):
            raise TypeError("integer index required (slices are not supported; use history())")
        j = i if i >= 0 else self.__index + 1 + i
        if j > self.__index:
            raise LookaheadError(f"bar {j} is after the decision bar {self.__index}")
        if j < 0:
            raise IndexError("index before the first bar")
        return self.__bars[j]

    def history(self, n: int) -> Tuple[HarnessBar, ...]:
        """The last n bars up to and including the decision bar (fewer at the start of the series)."""
        if n < 1:
            raise ValueError("n must be >= 1")
        return self.__bars.range(self.__index + 1 - n, self.__index + 1)

    def session_bars(self) -> Tuple[HarnessBar, ...]:
        """Bars of the current session up to and including the decision bar."""
        d = self.current.session_date
        out: List[HarnessBar] = []
        for j in range(self.__index, -1, -1):
            b = self.__bars[j]
            if b.session_date != d:
                break
            out.append(b)
        return tuple(reversed(out))

    def session_open_utc(self) -> datetime:
        return self.__sessions(self.current.session_date)[0]
